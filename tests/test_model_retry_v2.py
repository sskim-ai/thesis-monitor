"""Three physical attempts, FIFO retries and deadline accounting, entirely offline."""

import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import model_timeout_retry as retry, prospective_class_c_owner as registration
from app.services import production_model_transport as transport, research_no_send_run as research
from app.services.model_execution_plan import (
    compile_model_plan,
    CORE_SINGLETON_RETRY_V2,
    FrozenCohort,
)
from app.services.model_invocation_journal import read_invocation_journal
from app.services.production_b2_execution import (
    authorize_b2,
    execute_b2,
    ModelTransportError,
    ProductionB2ExecutionAuthorizationV3,
)
from app.services.production_model_profile import SolHighCallBudget, SolHighWirePolicy
from app.services.production_runtime_bridge import execute_stage_tail
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.unified_snapshot_contract import digest
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2
from tests import test_c41_combined_retry as fixture, test_c22bf_timeout as old
from tests.test_c41_combined_retry import offline as offline
from tests.test_production_b2_execution import request_and_auth, body, Transport

POLICY = retry.ALL_MODEL_STAGE_TWO_RETRY_V2


def proof(attempt):
    return dict(
        old.proof(attempt),
        policy_version=POLICY,
        timeout_seconds=300,
        elapsed_seconds=300,
        ended_at="2026-11-14T00:05:00+00:00",
    )


def admitted(folder, subjects=("AAA", "BBB", "CCC", "DDD"), *, core=False):
    base = fixture.plan_for("us", subjects)
    plan = compile_model_plan(
        base.cohort,
        topology="CANONICAL_PRODUCTION",
        batch_local_dependencies=True,
        execution_profile=SOL_HIGH_V2.contract,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2 if core else None,
    )
    binding = retry.b2_retry_binding(plan, POLICY)
    maximum = binding["maximum"]
    now = datetime.now(timezone.utc)
    approval = registration.record_backend_approval(
        registration.ApprovalDecision(
            event_id="SYNTHETIC_V2",
            approved=True,
            user_message_sha256=digest("OFFLINE"),
            effective_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(hours=4, minutes=30),
            subjects=subjects,
        )
    )
    ledger = SelectedRunLedger(
        path=folder / "campaign.jsonl",
        approval=approval,
        master_id="SYNTHETIC_V2",
        children={"us": dict(generation=plan.cohort.source_generation, subjects=list(subjects))},
        provider_caps={"kiwoom": 1},
        max_http=1,
        max_models=maximum,
        database_identity=dict(path="SYNTHETIC_NO_DB", device=0, inode=0),
        staged_markets=True,
        runtime_cap=dict(endpoints={"fixture": []}),
        wallclock_seconds_max=16200,
        timeout_retry_market="us",
        b2_retry_policy=POLICY,
        core_timeout_retry_mode=CORE_SINGLETON_RETRY_V2 if core else None,
    )
    apply = ledger._apply

    def synthetic(state, event, value):
        if event == "OPEN":
            state.update(active_markets=["us"], sources={"us": digest("SYNTHETIC_SOURCE")})
        return apply(state, event, value)

    ledger._apply = synthetic
    ledger._event(
        "MODEL_PLAN",
        market="us",
        sha256=plan.sha256,
        slots=len(plan.slots),
        slot_ids=[s.slot_id for s in plan.slots],
        slot_stages=binding["slot_stages"],
        b2_retry_binding=binding,
    )
    runtime = folder / "runtime"
    budget = SolHighCallBudget(
        plan=plan,
        approved_max_invocations=maximum,
        approved_plan_sha256=plan.sha256,
        journal_path=runtime / "invocation-ledger" / plan.cohort.run_id / "events.jsonl",
        run_ledger=ledger,
        b2_retry_policy=POLICY,
    )
    return plan, budget, runtime


def accept_before(plan, budget, stage):
    order = ("MARKET", "CORE", "A", "B", "B2")
    for i, slot in enumerate(plan.slots):
        if order.index(slot.stage) >= order.index(stage):
            continue
        row = fixture.payload_for(plan, slot)
        scope = budget.bind_stage(slot.stage, row)
        attempt = old.attempt(i + 1)
        budget.consume(None, slot.stage, row["payload_sha256"], slot_scope=scope, attempt=attempt)
        budget.record_acceptance(
            slot.slot_id, payload_sha256=row["payload_sha256"], output_sha256=digest(slot.slot_id)
        )


@pytest.mark.parametrize("stage", ["A", "B", "B2"])
def test_v2_real_journals_round_two_only_failed_slots(tmp_path, stage):
    plan, budget, _ = admitted(tmp_path)
    accept_before(plan, budget, stage)
    slots = [s for s in plan.slots if s.stage == stage]
    calls = []
    scopes = {}

    async def issue(slot, again):
        row = fixture.payload_for(plan, slot)
        if not again:
            scopes[slot.slot_id] = budget.bind_stage(stage, row)
        ordinal = len(budget.attempts.get(slot.slot_id, ())) + 1
        attempt = old.attempt(100 + len(calls), ordinal)
        budget.consume(
            None, stage, row["payload_sha256"], slot_scope=scopes[slot.slot_id], attempt=attempt
        )
        calls.append((slot.slot_id, ordinal))
        if slot == slots[0]:
            p = proof(attempt)
            pending = budget.confirmed_timeout(slot.slot_id, p)
            exc = ModelTransportError("TRANSPORT_TIMEOUT")
            exc.slot_id, exc.confirmed_timeout, exc.deferred_retry_pending = (
                slot.slot_id,
                p,
                pending,
            )
            raise exc
        budget.record_acceptance(
            slot.slot_id, payload_sha256=row["payload_sha256"], output_sha256=digest(slot.slot_id)
        )
        return "accepted"

    rows = asyncio.run(execute_stage_tail([(s.slot_id, s) for s in slots], issue, budget=budget))
    assert calls == [(s.slot_id, 1) for s in slots] + [(slots[0].slot_id, 2), (slots[0].slot_id, 3)]
    assert set(rows) == {s.slot_id for s in slots[1:]}
    state = read_invocation_journal(budget.journal.path.read_bytes())
    assert state["physical_calls"] == budget.run_ledger.state()["model_total"]
    assert len(state["attempts"][slots[0].slot_id]) == 3
    omitted = retry.timeout_omissions(plan, budget.exhausted, budget.bound, budget.attempts)
    assert all(r["attempts"] == 3 for r in omitted.values())
    with pytest.raises(ValueError):
        budget.journal.transact(
            "RETRY_ATTEMPT", slot_id=slots[0].slot_id, attempt=old.attempt(999, 4)
        )


def test_v2_legacy_proof_cannot_authorize_new_retry(tmp_path):
    plan, budget, _ = admitted(tmp_path, ("AAA",))
    slot = plan.slots[0]
    row = fixture.payload_for(plan, slot)
    scope = budget.bind_stage("MARKET", row)
    a = old.attempt(1)
    budget.consume(None, "MARKET", row["payload_sha256"], slot_scope=scope, attempt=a)
    before = budget.journal.path.read_bytes()
    with pytest.raises(ValueError, match="timeout_policy"):
        budget.confirmed_timeout(slot.slot_id, old.proof(a))
    assert budget.journal.path.read_bytes() == before


@pytest.mark.parametrize("retry_started", [False, True])
def test_v2_deadline_omission_keeps_real_attempt_count(tmp_path, retry_started):
    plan, budget, _ = admitted(tmp_path, ("AAA",))
    accept_before(plan, budget, "B2")
    slot = plan.slots[-1]
    row = fixture.payload_for(plan, slot)
    scope = budget.bind_stage("B2", row)
    if retry_started:
        a = old.attempt(100)
        budget.consume(None, "B2", row["payload_sha256"], slot_scope=scope, attempt=a)
        assert budget.confirmed_timeout(slot.slot_id, proof(a))
        budget.close_deferred_retry(slot.slot_id, "NOT_ATTEMPTED_DEADLINE")
    else:
        budget.close_unstarted_slot(slot.slot_id, "NOT_ATTEMPTED_DEADLINE")
    state = read_invocation_journal(budget.journal.path.read_bytes())
    omitted = retry.timeout_omissions(
        plan,
        budget.exhausted,
        budget.bound,
        budget.attempts,
        not_attempted=state["not_attempted"],
        deferred_not_attempted=state["deferred_not_attempted"],
    )
    item = omitted["AAA"]
    assert item["attempts"] == int(retry_started)
    assert item["status"] == (
        "B2_UNISSUED_TIMEOUT" if retry_started else "B2_NOT_ATTEMPTED_DEADLINE"
    )
    assert (
        state["physical_calls"]
        == budget.run_ledger.state()["model_total"]
        == 4 + int(retry_started)
    )
    messages = [dict(message_id="MARKET_US", NO_SEND=True, text="Accepted synthetic market")]
    retry.verify_render_partition(
        messages=messages,
        subjects=("AAA",),
        slots=plan.slots,
        b2={"rows": {}, "unissued": omitted},
        journal=state,
        accepted_content_sha256=digest(messages),
        plan=plan,
    )
    budget.run_ledger._event(
        "RENDER_MARKET",
        market="us",
        timeout_slots=sorted(state["exhausted"]),
        result_sha256=digest(messages),
    )
    assert budget.run_ledger.state()["state"] == "RENDERED_NO_SEND"


def test_v2_core_child_second_try_preserves_parent_lineage(tmp_path):
    plan, budget, _ = admitted(tmp_path, ("AAA", "BBB"), core=True)
    accept_before(plan, budget, "CORE")
    parent = next(s for s in plan.slots if s.stage == "CORE")
    row = fixture.payload_for(plan, parent)
    scope = budget.bind_stage("CORE", row)
    a = old.attempt(100)
    budget.consume(None, "CORE", row["payload_sha256"], slot_scope=scope, attempt=a)
    assert budget.confirmed_timeout(parent.slot_id, proof(a))
    children = list(plan.core_recovery_slots)
    for i, child in enumerate(children):
        row = fixture.payload_for(plan, child)
        scope = budget.bind_stage("CORE", row)
        a = old.attempt(110 + i)
        budget.consume(None, "CORE", row["payload_sha256"], slot_scope=scope, attempt=a)
        if i == 0:
            assert budget.confirmed_timeout(child.slot_id, proof(a))
        else:
            budget.record_acceptance(
                child.slot_id,
                payload_sha256=row["payload_sha256"],
                output_sha256=digest(child.slot_id),
            )
    child = children[0]
    scope = budget.bound[child.slot_id]
    a = old.attempt(120, 2)
    budget.consume(None, "CORE", scope["payload_sha256"], slot_scope=scope, attempt=a)
    budget.record_acceptance(
        child.slot_id, payload_sha256=scope["payload_sha256"], output_sha256=digest(child.slot_id)
    )
    completion = budget.close_core_recovery(parent.slot_id, {})
    assert completion["AAA"]["attempts"] == 3 and completion["BBB"]["attempts"] == 2
    assert budget.bound[child.slot_id]["core_recovery"]["max_subject_attempts"] == 3
    assert budget.physical_calls == 5 and budget.run_ledger.state()["model_total"] == 5


def test_b2_v3_keeps_three_distinct_receipts_and_old_auth(tmp_path):
    request, _, binding = request_and_auth()
    auth = authorize_b2(request, **binding, execution_profile=SOL_HIGH_V2)
    assert type(auth) is ProductionB2ExecutionAuthorizationV3 and auth.timeout_seconds == 300
    assert authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1).timeout_seconds == 600
    model = Transport(
        [ModelTransportError("timeout"), ModelTransportError("timeout"), body(request)]
    )
    for i in range(2):
        with pytest.raises(ModelTransportError):
            asyncio.run(
                execute_b2(
                    request,
                    auth,
                    current_binding=binding,
                    transport=model,
                    directory=tmp_path,
                    deferred_retry=bool(i),
                )
            )
    accepted = asyncio.run(
        execute_b2(
            request,
            auth,
            current_binding=binding,
            transport=model,
            directory=tmp_path,
            deferred_retry=True,
        )
    )
    assert [r["ordinal"] for r in accepted["attempts"]] == [1, 2, 3]
    assert len(model.calls) == 3
    assert all(call[1]["timeout"] == 300 for call in model.calls)
    assert (tmp_path / "attempt-1/receipt.json").exists() and (
        tmp_path / "attempt-3/response.raw"
    ).exists()


def test_spacing_is_monotonic_shared_and_cancel_does_not_charge(tmp_path, monkeypatch):
    model = object.__new__(transport.OfficialProductionModelTransport)
    model.execution_profile = SOL_HIGH_V2
    model.runtime_root = tmp_path / "run1"
    model.spacing_root = tmp_path / "shared"
    model._spacing_lock = None
    model.collection_deadline = None
    clock = [100.0]
    sleeps = []
    monkeypatch.setattr(transport, "monotonic", lambda: clock[0])
    monkeypatch.setattr(research, "current_stage_timer", lambda: None)

    async def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(transport.asyncio, "sleep", sleep)
    asyncio.run(model._wait_spacing())
    assert sleeps == []
    model._release_spacing(completed=True)
    clock[0] = 104.0
    second = object.__new__(transport.OfficialProductionModelTransport)
    second.execution_profile = SOL_HIGH_V2
    second.runtime_root = tmp_path / "run2"
    second.spacing_root = model.spacing_root
    second._spacing_lock = None
    second.collection_deadline = None
    asyncio.run(second._wait_spacing())
    assert sleeps == [11.0]
    second._release_spacing(completed=True)

    async def cancelled(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(transport.asyncio, "sleep", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(model._wait_spacing())
    assert model._spacing_lock is None
    assert not list(tmp_path.glob("*-/production-authorization.json"))


class V2Worker:
    returncode = 0
    pid = 987654321

    def __init__(self, outcome, calls):
        self.outcome, self.calls = outcome, calls

    async def communicate(self, raw):
        frame = json.loads(raw)
        bound = transport.request_from_frame(frame)
        assert transport.request_profile(bound) == SOL_HIGH_V2
        folder = Path(frame["directory"])
        auth = json.loads((folder / "production-authorization.json").read_bytes())
        self.calls.append(auth)
        assert (
            auth["timeout"] == 300
            and frame["execution_policy"]["max_calls"] == 1
            and frame["execution_policy"]["retries"] == 0
        )
        if self.outcome == "timeout":
            p = proof(
                dict(
                    attempt_id=frame["request_id"],
                    prompt_sha256=frame["prompt_sha256"],
                    schema_sha256=frame["schema_sha256"],
                )
            )
            (folder / "events.jsonl").write_bytes(
                b'{"type":"thread.started"}\n{"type":"turn.started"}\n'
            )
            durable_json(
                folder / "market-cli-dispatch.json",
                dict(
                    timeout_seconds=300,
                    sandbox="read-only",
                    model="gpt-6.1-sol",
                    effort="high",
                    dispatched_at=p["started_at"],
                ),
                exclusive=True,
            )
            durable_json(
                folder / "market-cli-exit.json",
                dict(
                    timed_out=True,
                    process_started=True,
                    cli_returncode=-9,
                    event_scan_truncated=False,
                    completed_turns=0,
                    first_event="thread.started",
                    last_event="turn.started",
                    elapsed_seconds=300,
                    ended_at=p["ended_at"],
                ),
                exclusive=True,
            )
            durable_json(
                folder / "transport-receipt.json",
                dict(
                    status="FAIL",
                    error_code="TRANSPORT_TIMEOUT",
                    process_started=True,
                    cli_returncode=-9,
                ),
                exclusive=True,
            )
        else:
            from app.services.official_codex_shadow_transport_service import command_prefix

            output = folder / "raw-output.json"
            output.write_bytes(self.outcome if isinstance(self.outcome, bytes) else b"{}")
            inputs = folder / "approved-input"
            verified = dict(
                execution_policy=frame["execution_policy"],
                request_id=frame["request_id"],
                command=[
                    str(bound.binding.executable),
                    *command_prefix(SOL_HIGH_V2),
                    "--output-schema",
                    str(inputs / "provider-wire-schema.json"),
                    "-o",
                    str(output),
                    "-",
                ],
                qualification_sha256=bound.binding.qualification_sha256,
                prompt_sha256=bound.prompt_sha256,
                schema_sha256=bound.schema_sha256,
                model_plan_scope=bound.model_plan_scope,
                transport_attempts=1,
                raw_sha256=sha256_bytes(output.read_bytes()),
                raw_bytes=output.stat().st_size,
                cli_returncode=0,
                input_boundary={"state": "DECLARED_INPUT_WITH_DOCUMENTED_RUNTIME_LIMITS"},
            )
            durable_json(
                folder / "market-cli-exit.json",
                dict(process_started=True, cli_returncode=0, timed_out=False),
                exclusive=True,
            )
            durable_json(
                folder / "transport-receipt.json",
                dict(status="PASS", transport=verified),
                exclusive=True,
            )
        return b"", b""

    async def wait(self):
        return self.returncode


def v2_binding(tmp_path, monkeypatch):
    from tests.test_c22y_sol_high_contract import qualify_fixture
    from tests.test_official_codex_shadow_transport import invocation

    old_binding = qualify_fixture(invocation.__wrapped__(tmp_path, monkeypatch))
    value = json.loads(old_binding.qualification_path.read_bytes())
    value.update(
        execution_profile=SOL_HIGH_V2.model_request(), profile_contract=SOL_HIGH_V2.contract
    )
    path = old_binding.qualification_path.with_name("v2-qualification.json")
    path.write_text(json.dumps(value))
    return replace(
        old_binding, qualification_path=path, qualification_sha256=sha256_bytes(path.read_bytes())
    )


def fake_pacing(monkeypatch):
    now = [1000.0]
    sleeps = []
    monkeypatch.setattr(transport, "monotonic", lambda: now[0])

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(transport.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(retry.os, "killpg", lambda *a: (_ for _ in ()).throw(ProcessLookupError()))
    return now, sleeps


def test_v2_real_worker_frames_all_stages_three_attempts(tmp_path, monkeypatch):
    plan, budget, runtime = admitted(tmp_path, ("AAA",))
    bind = v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *args: None)
    _, sleeps = fake_pacing(monkeypatch)
    outcomes = iter(["timeout", "timeout", "pass"] * 5)
    calls = []

    async def worker(*a, **kw):
        return V2Worker(next(outcomes), calls)

    model = transport.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=runtime,
        execution_profile=SOL_HIGH_V2,
        call_budget=budget,
        worker_factory=worker,
    )
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)

    async def run():
        for stage in ("MARKET", "CORE", "A", "B", "B2"):
            slots = [s for s in plan.slots if s.stage == stage]
            scopes = {}

            async def issue(slot, again):
                row = fixture.payload_for(plan, slot)
                if not again:
                    scopes[slot.slot_id] = budget.bind_stage(stage, row)
                raw = await model.request(
                    row["payload"],
                    model="gpt-6.1-sol",
                    effort="high",
                    timeout=300,
                    stage=stage,
                    slot_scope=scopes[slot.slot_id],
                    deferred_retry=again,
                )
                budget.record_acceptance(
                    slot.slot_id,
                    payload_sha256=row["payload_sha256"],
                    output_sha256=sha256_bytes(raw),
                )
                return raw

            bound = research._split_stage_deadline(research.stage_deadline(plan, stage), 600)
            timer = research._StageTimer(
                bound, asyncio.get_running_loop(), asyncio.get_running_loop().time() + 16200, 2
            )
            token = research._stage_timer.set(timer)
            try:
                async with timer.timeout:
                    if stage == "MARKET":
                        await issue(slots[0], False)
                    else:
                        await execute_stage_tail(
                            [(s.slot_id, s) for s in slots], issue, budget=budget
                        )
            finally:
                research._stage_timer.reset(token)

    asyncio.run(run())
    assert len(calls) == 15 == budget.physical_calls == budget.run_ledger.state()["model_total"]
    assert len(budget.accepted) == 5 and [c["ordinal"] for c in calls] == [1, 2, 3] * 5
    assert sleeps == [15.0] * 14
    assert all(
        c["execution_policy"] == asdict(SolHighWirePolicy.for_profile(SOL_HIGH_V2)) for c in calls
    )


@pytest.mark.parametrize(
    "outcomes", [("timeout", "timeout", "pass"), ("timeout", "timeout", "timeout")]
)
def test_saved_v2_three_attempt_frames_and_independent_receipts(tmp_path, monkeypatch, outcomes):
    bind = v2_binding(tmp_path, monkeypatch)
    request, _, current = request_and_auth()
    auth = authorize_b2(request, **current, execution_profile=SOL_HIGH_V2)
    model = transport.saved_b2_transport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=tmp_path / "runtime",
        market="us",
        opening_session="2026-12-04",
        invocation_run_id="saved-new",
        base_terminal_sha256=digest("base"),
        candidates=[(request, auth, current)],
        collection_end=datetime.now(timezone.utc) + timedelta(seconds=1200),
    )
    _, sleeps = fake_pacing(monkeypatch)
    model.collection_deadline = 2200.0
    calls = []
    sequence = iter(outcomes)

    async def worker(*a, **kw):
        outcome = next(sequence)
        return V2Worker(body(request) if outcome == "pass" else outcome, calls)

    model.worker_factory = worker
    directory = tmp_path / "opening"
    run = execute_b2(request, auth, current_binding=current, transport=model, directory=directory)
    if outcomes[-1] == "pass":
        result = asyncio.run(run)
        assert [x["ordinal"] for x in result["attempts"]] == [1, 2, 3]
    else:
        with pytest.raises(ModelTransportError, match="TRANSPORT_TIMEOUT"):
            asyncio.run(run)
        assert not (directory / "accepted.json").exists()
    assert len(calls) == model.total == 3 and sleeps == [15.0, 15.0]
    assert [c["ordinal"] for c in calls] == [1, 2, 3] and all(c["maximum"] == 3 for c in calls)
    outcome = json.loads(next(model.call_budget.journal.root.glob("*.outcome.json")).read_bytes())
    assert outcome["physical_attempts"] == 3
    assert outcome["status"] == ("ACCEPTED" if outcomes[-1] == "pass" else "FAILED")
    assert (
        transport.saved_b2_observation(model.runtime_root, "saved-new", auth.ticker)["attempt"] == 3
    )
    with pytest.raises(ValueError, match="budget_exhausted"):
        model.call_budget.journal.reserve(auth.ticker, "another-attempt")


@pytest.mark.parametrize("second_child_result", ["pass", "timeout"])
def test_core_bridge_v2_retries_failed_singletons_after_first_round(
    tmp_path, monkeypatch, second_child_result
):
    from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1

    plan, budget, runtime = admitted(tmp_path, ("AAA", "BBB", "CCC", "DDD"), core=True)
    bind = v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *args: None)
    fake_pacing(monkeypatch)
    calls = []
    # MARKET; two failed parents; four child first calls; only AAA and CCC retry.
    outcomes = iter(
        [
            "pass",
            "timeout",
            "timeout",
            "timeout",
            "pass",
            "timeout",
            "pass",
            "pass",
            second_child_result,
        ]
    )

    async def worker(*a, **kw):
        return V2Worker(next(outcomes), calls)

    model = transport.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=runtime,
        execution_profile=SOL_HIGH_V2,
        call_budget=budget,
        worker_factory=worker,
    )
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)
    bridge = ProductionRuntimeBridgeV1(
        settings=None,
        sources=None,
        model=model,
        delivery=None,
        clock=None,
        execution_profile=SOL_HIGH_V2,
    )
    accepted = []
    closures = []
    session = SimpleNamespace(
        gen=plan.cohort.run_id,
        verify_model_build=lambda *args: None,
        accept=lambda stage, item, output: accepted.append((stage, tuple(item["subjects"]))),
        build_core_recovery=lambda parent, child_batch_id, ticker: fixture.payload_for(
            plan, next(s for s in plan.core_recovery_slots if s.batch_id == child_batch_id)
        ),
        mark_core_recovery=lambda parent, rows: closures.append(rows),
    )

    async def run():
        for stage in ("MARKET", "CORE"):
            bound = research._split_stage_deadline(research.stage_deadline(plan, stage), 600)
            timer = research._StageTimer(
                bound, asyncio.get_running_loop(), asyncio.get_running_loop().time() + 16200, 8
            )
            token = research._stage_timer.set(timer)
            try:
                async with timer.timeout:
                    if stage == "MARKET":
                        slot = plan.slots[0]
                        await bridge._invoke(
                            session, stage, fixture.payload_for(plan, slot), tmp_path / "market"
                        )
                    else:
                        parents = [
                            fixture.payload_for(plan, s) for s in plan.slots if s.stage == "CORE"
                        ]
                        await bridge._run_core_recovery(session, parents, budget, tmp_path / "core")
            finally:
                research._stage_timer.reset(token)

    asyncio.run(run())
    assert len(calls) == 9 == budget.physical_calls == budget.run_ledger.state()["model_total"]
    assert [c["slot_scope"]["subjects"] for c in calls[3:]] == [
        ["AAA"],
        ["BBB"],
        ["CCC"],
        ["DDD"],
        ["AAA"],
        ["CCC"],
    ]
    assert [c["ordinal"] for c in calls[3:]] == [1, 1, 1, 1, 2, 2]
    resolved = {t: r for part in budget.core_completed.values() for t, r in part.items()}
    assert resolved["AAA"]["attempts"] == 3 and resolved["AAA"]["status"] == "ACCEPTED"
    assert resolved["CCC"]["attempts"] == 3
    assert resolved["CCC"]["status"] == (
        "ACCEPTED" if second_child_result == "pass" else "CORE_UNISSUED_TIMEOUT"
    )
    assert len(closures) == 2
    assert not any(c[1] == ("AAA", "BBB", "CCC") and c[0] == "CORE" for c in accepted)


def test_saved_v2_cold_recovery_last_attempt_preserves_all_receipts(tmp_path, monkeypatch):
    from app.services.production_b2_execution import recover_saved_b2, verify_accepted_artifact

    bind = v2_binding(tmp_path, monkeypatch)
    request, _, current = request_and_auth()
    auth = authorize_b2(request, **current, execution_profile=SOL_HIGH_V2)
    model = transport.saved_b2_transport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=tmp_path / "runtime",
        market="us",
        opening_session="2026-12-04",
        invocation_run_id="saved-recover",
        base_terminal_sha256=digest("base"),
        candidates=[(request, auth, current)],
        collection_end=datetime.now(timezone.utc) + timedelta(seconds=1200),
    )
    fake_pacing(monkeypatch)
    model.collection_deadline = 2200.0
    sequence = iter(["timeout", "timeout", body(request)])

    async def worker(*a, **kw):
        return V2Worker(next(sequence), [])

    model.worker_factory = worker
    directory = tmp_path / "opening"
    result = asyncio.run(
        execute_b2(request, auth, current_binding=current, transport=model, directory=directory)
    )
    (directory / "accepted.json").unlink()
    recovered = recover_saved_b2(request, auth, current_binding=current, directory=directory)
    assert recovered == result and model.total == 3
    assert (
        verify_accepted_artifact(directory, result, auth.model_dump(mode="json"), archived=True)
        == request
    )
    observation = transport.saved_b2_observation(model.runtime_root, "saved-recover", auth.ticker)
    assert (
        observation["physical_attempts"]
        == observation["worker_dispatched_count"]
        == observation["cli_started_count"]
        == 3
    )
    assert observation["worker_dispatch_unobserved_count"] == 0
    (directory / "accepted.json").unlink()
    (directory / "attempt-3/receipt.json").unlink()
    (directory / "attempt-3/response.raw").unlink()
    assert (
        recover_saved_b2(
            request,
            auth,
            current_binding=current,
            directory=directory,
            runtime_root=model.runtime_root,
            invocation_run_id="saved-recover",
        )
        == result
    )
    assert model.total == 3


def test_v2_transport_cannot_execute_old_profile_under_new_plan(tmp_path):
    _, budget, runtime = admitted(tmp_path, ("AAA",))
    with pytest.raises(ValueError, match="execution_profile_plan_mismatch"):
        transport.OfficialProductionModelTransport(
            binding={}, runtime_root=runtime, execution_profile=SOL_HIGH_V1, call_budget=budget
        )
    assert budget.physical_calls == budget.run_ledger.state()["model_total"] == 0


def test_worker_frame_rejects_profile_plan_mismatch_before_cli(tmp_path, monkeypatch):
    plan, budget, runtime = admitted(tmp_path, ("AAA",))
    bind = v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *a: None)
    fake_pacing(monkeypatch)
    calls = []

    class Tampered(V2Worker):
        async def communicate(self, raw):
            frame = json.loads(raw)
            path = Path(frame["directory"]) / "production-authorization.json"
            original = path.read_bytes()
            authorization = json.loads(original)
            policy = asdict(SolHighWirePolicy())
            authorization.update(execution_policy=policy, timeout=600)
            path.write_text(json.dumps(authorization))
            frame.update(
                execution_policy=policy, authorization_sha256=sha256_bytes(path.read_bytes())
            )
            with pytest.raises(ValueError, match="execution_profile_plan_mismatch"):
                transport.request_from_frame(frame)
            path.write_bytes(original)
            return await super().communicate(raw)

    async def worker(*a, **kw):
        return Tampered("pass", calls)

    model = transport.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=runtime,
        execution_profile=SOL_HIGH_V2,
        call_budget=budget,
        worker_factory=worker,
    )
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)
    slot = plan.slots[0]
    row = fixture.payload_for(plan, slot)
    scope = budget.bind_stage("MARKET", row)

    async def run():
        bound = research._split_stage_deadline(research.stage_deadline(plan, "MARKET"), 600)
        timer = research._StageTimer(
            bound, asyncio.get_running_loop(), asyncio.get_running_loop().time() + 16200, 2
        )
        token = research._stage_timer.set(timer)
        try:
            async with timer.timeout:
                return await model.request(
                    row["payload"],
                    model="gpt-6.1-sol",
                    effort="high",
                    timeout=300,
                    stage="MARKET",
                    slot_scope=scope,
                )
        finally:
            research._stage_timer.reset(token)

    assert asyncio.run(run()) == b"{}"
    assert len(calls) == 1


def test_exact_v2_short_window_is_unstarted_and_receipted(tmp_path, monkeypatch):
    from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1

    plan, budget, runtime = admitted(tmp_path, ("AAA",))
    bind = v2_binding(tmp_path, monkeypatch)
    monkeypatch.setattr(FrozenCohort, "verify_source_owner", lambda *a: None)
    fake_pacing(monkeypatch)
    model = transport.OfficialProductionModelTransport(
        binding=json.loads(json.dumps(asdict(bind), default=str)),
        runtime_root=runtime,
        execution_profile=SOL_HIGH_V2,
        call_budget=budget,
        worker_factory=lambda *a, **kw: pytest.fail("worker must not start"),
    )
    model.bind_cycle(market="us", run_id=plan.cohort.run_id)
    model.exact_research_model_window = True
    bridge = ProductionRuntimeBridgeV1(
        settings=None,
        sources=None,
        model=model,
        delivery=None,
        clock=None,
        execution_profile=SOL_HIGH_V2,
    )
    session = SimpleNamespace(verify_model_build=lambda *args: None, accept=lambda *args: None)
    slot = plan.slots[0]
    row = fixture.payload_for(plan, slot)

    async def run():
        bound = research._split_stage_deadline(research.stage_deadline(plan, "MARKET"), 600)
        timer = research._StageTimer(
            bound, asyncio.get_running_loop(), asyncio.get_running_loop().time() + 100, 2
        )
        token = research._stage_timer.set(timer)
        try:
            async with timer.timeout:
                await bridge._invoke(session, "MARKET", row, tmp_path / "market")
        finally:
            research._stage_timer.reset(token)

    with pytest.raises(
        transport.ModelDeadlineBeforeDispatch, match="EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT"
    ):
        asyncio.run(run())
    receipt = json.loads((tmp_path / "market/attempt-1/receipt.json").read_bytes())
    assert (
        receipt["classification"] == "NOT_DISPATCHED" and receipt["physical_call_consumed"] is False
    )
    assert model.total == budget.physical_calls == budget.run_ledger.state()["model_total"] == 0
    assert not list(runtime.glob("*/production-authorization.json"))


@pytest.mark.parametrize("clock_value", [float("nan"), float("inf"), -1.0])
def test_spacing_invalid_clock_releases_lock_without_dispatch(tmp_path, monkeypatch, clock_value):
    model = object.__new__(transport.OfficialProductionModelTransport)
    model.execution_profile = SOL_HIGH_V2
    model.runtime_root = tmp_path
    model._spacing_lock = None
    model.collection_deadline = None
    (tmp_path / "model-call-spacing-v2.json").write_text(
        json.dumps(
            dict(
                contract="model-call-spacing-v2",
                cleanup_monotonic=clock_value,
                cleanup_at="2026-12-04T00:00:00Z",
            )
        )
    )
    with pytest.raises(ValueError, match="spacing_receipt_invalid"):
        asyncio.run(model._wait_spacing())
    assert model._spacing_lock is None
