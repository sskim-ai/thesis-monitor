"""Offline opening crash points and admission. No subprocess or financial provider is started."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import preopen_b2_supplement as supplement
from app.services import preopen_briefing, preopen_delivery as delivery, preopen_roster, production_b2_execution
from app.services import production_model_transport, stock_render_context
from app.services.production_b2_execution import ModelTransportError, SemanticReject
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest


DAY = date(2026, 12, 1)
START = datetime(2026, 12, 1, 13, 30, tzinfo=timezone.utc)


def scope(root, recipient="one"):
    return dict(root=root, market="us", opening_session=DAY, recipient_fingerprint=digest(recipient))


def test_nonblocking_opening_lock_and_recipient_independent_freeze(tmp_path):
    args = dict(root=tmp_path, market="us", opening_session=DAY)
    with delivery.opening_guard(**args) as opening:
        with delivery.opening_guard(**args) as other:
            assert other is None
        preview = asyncio.run(delivery.freeze_opening(opening=opening, **scope(tmp_path),
            messages=[dict(message_id="original", text="기존 문안")], metadata={"generated_at": START.isoformat()}))
    with delivery.opening_guard(**args) as reopened:
        assert reopened == opening
        same = asyncio.run(delivery.reconcile_opening(opening=opening, **scope(tmp_path)))
        assert same["duplicate"] and same["preview_path"] == preview["preview_path"]
        other = asyncio.run(delivery.reconcile_opening(opening=opening, **scope(tmp_path, "other")))
        assert other["status"] == "OPENING_ALREADY_FROZEN" and not other["preview_path"]


@pytest.mark.parametrize("manifest_written", [False, True])
def test_freeze_intent_restart_preserves_content_and_time(tmp_path, monkeypatch, manifest_written):
    args = dict(root=tmp_path, market="us", opening_session=DAY)
    with delivery.opening_guard(**args) as opening:
        with monkeypatch.context() as m:
            def interrupt(*args, **kwargs):
                raise InterruptedError
            m.setattr(delivery, "_save_pointer" if manifest_written else "deliver_preopen", interrupt)
            with pytest.raises(InterruptedError):
                asyncio.run(delivery.freeze_opening(opening=opening, **scope(tmp_path),
                    messages=[dict(message_id="one", text="준비된 문안")], metadata={"generated_at": START.isoformat()}))
        frozen = load_json(opening/"freeze-intent.json")
        assert not (opening/"completed.json").exists()
        if manifest_written:
            monkeypatch.setattr(preopen_briefing, "render_briefing", lambda *a, **k: pytest.fail("rerender"))
        result = asyncio.run(delivery.reconcile_opening(opening=opening, **scope(tmp_path)))
        assert result["status"] == "COMPLETE"
        assert load_json(tmp_path/frozen["preview"]) == frozen["manifest"]
        assert load_json(opening/"completed.json")["manifest_sha256"] == frozen["manifest_sha256"]


def test_conflicting_manifest_is_never_replaced(tmp_path, monkeypatch):
    with delivery.opening_guard(root=tmp_path, market="us", opening_session=DAY) as opening:
        with monkeypatch.context() as m:
            def interrupt(*args):
                raise InterruptedError
            m.setattr(delivery, "_save_pointer", interrupt)
            with pytest.raises(InterruptedError):
                asyncio.run(delivery.freeze_opening(opening=opening, **scope(tmp_path),
                    messages=[dict(message_id="one", text="원본")], metadata={}))
        intent = load_json(opening/"freeze-intent.json")
        preview = tmp_path/intent["preview"]
        conflicting = dict(intent["manifest"], metadata={"changed":True})
        durable_json(preview, conflicting)
        with pytest.raises(ValueError, match="frozen_manifest_conflict"):
            asyncio.run(delivery.reconcile_opening(opening=opening, **scope(tmp_path)))
        assert load_json(preview)==conflicting and not (opening/"completed.json").exists()


def test_malformed_unrelated_legacy_preview_does_not_block_new_opening(tmp_path):
    with delivery.opening_guard(root=tmp_path, market="us", opening_session=DAY) as opening:
        old_path = tmp_path / "no-send" / digest("earlier unrelated scope") / "preview.json"
        durable_json(old_path, {"scope": {"market": "kr"}})
        assert asyncio.run(delivery.reconcile_opening(opening=opening, **scope(tmp_path))) is None


class Auth(SimpleNamespace):
    def model_dump(self, *, mode):
        return vars(self)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    opening = tmp_path/"openings"/"us"/DAY.isoformat()
    opening.mkdir(parents=True)
    tickers = ("ALPHA", "BETA", "GAMMA", "DELTA")
    base = SimpleNamespace(status="PARTIAL", is_current=True, generation_id="original-gen", cutoff=START-timedelta(days=1),
        source_generation_id="source-gen", terminal={"child_binding":{"include_summary":True}},
        subjects=tickers+("HEALTHY","CORE"), omitted={**{t:dict(status="B2_UNISSUED_TIMEOUT") for t in tickers},
        "CORE":dict(status="CORE_UNISSUED_TIMEOUT")})
    now=[START]
    window = SimpleNamespace(opening_session=DAY, collection_end=START+timedelta(seconds=1400))
    behaviors={}
    observations={}
    calls=[]
    def load(*, ticker, **kwargs):
        if ticker in behaviors and isinstance(behaviors[ticker], ValueError):
            raise behaviors[ticker]
        auth=Auth(ticker=ticker, request_sha256=digest(ticker), prompt_sha256=digest("prompt"),
                  schema_sha256=digest("schema"), authority_sha256=digest("authority"), timeout_seconds=600)
        return SimpleNamespace(request={"ticker":ticker}, authorization=auth, current_binding={}, descriptor_sha256=digest(ticker))
    def finish(ctx, accepted):
        return {"message_id":ctx.authorization.ticker,"text":accepted["text"],"NO_SEND":True}
    def make(**kwargs):
        return SimpleNamespace(observations={})
    async def execute(request, authorization, *, current_binding, transport, directory):
        ticker=authorization.ticker
        calls.append(ticker)
        transport.observations[ticker]=dict(worker_dispatched=True,cli_started=True, **observations.get(ticker, {"worker_group_reaped": True}))
        error=behaviors.get(ticker)
        if isinstance(error, BaseException):
            raise error
        if callable(error):
            error()
        accepted={"text":ticker,"status":"PASS"}
        durable_json(directory/"accepted.json",accepted)
        return accepted
    def validate(market, base, ticker, message):
        if behaviors.get(ticker)=="render-reject":
            raise ValueError
    monkeypatch.setattr(stock_render_context,"load_saved_render_context",load)
    monkeypatch.setattr(stock_render_context,"finish_saved_render_context",finish)
    monkeypatch.setattr(preopen_briefing,"validate_supplement_detail",validate)
    monkeypatch.setattr(production_model_transport,"saved_b2_transport",make)
    monkeypatch.setattr(production_model_transport,"saved_b2_observation",lambda *args: {})
    monkeypatch.setattr(supplement,"execute_b2",execute)
    monkeypatch.setattr(production_b2_execution,"recover_saved_b2",
                        lambda *args,directory,**kwargs: load_json(directory/"accepted.json"))
    def prepare():
        return supplement.prepare_supplement(opening, "us", window, base, tmp_path)
    def complete(plan, *, unavailable=None):
        return asyncio.run(supplement.complete_supplement(plan, clock=lambda:now[0], runtime={"runtime_root":tmp_path/"worker"},
                                                          unavailable=unavailable))
    return SimpleNamespace(prepare=prepare,complete=complete,base=base,window=window,now=now,behavior=behaviors,
                           calls=calls,opening=opening,tickers=tickers,observations=observations)


@pytest.mark.parametrize("status, current", [("COMPLETE",True),("CORRUPT",False),("PARTIAL",False),("IN_PROGRESS",False)])
def test_ineligible_base_skips_all_contexts(setup, status, current):
    setup.base.status=status; setup.base.is_current=current
    plan=setup.prepare()
    assert plan.contexts == {} and not (setup.opening/"supplement-plan.json").exists()


def test_eligibility_input_isolation_and_reused_accepted(setup):
    setup.behavior["BETA"] = ValueError("BASE_REQUEST_CONTRACT_INCOMPATIBLE")
    p=setup.prepare()
    items, report=setup.complete(p)
    assert set(setup.calls)=={"ALPHA","GAMMA","DELTA"} and report["planned"]==report["model_calls"]==3
    assert items["BETA"]["status"]=="BASE_REQUEST_CONTRACT_INCOMPATIBLE"
    assert report["model_accepted"]==report["rendered_completed"]==3
    again, report2=setup.complete(setup.prepare())
    assert len(setup.calls)==3 and again==items and report2==report


def test_unusable_optional_context_cache_preserves_original_omissions(setup, tmp_path):
    (tmp_path / "render-contexts").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    rows, report = setup.complete(setup.prepare())
    assert not setup.calls and not report["planned"] and report["deferred"] == len(setup.tickers) + 1
    assert rows['CORE']['status'] == 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'
    assert all(rows[t]["status"] == "BASE_RENDER_INPUT_UNAVAILABLE" for t in setup.tickers)


def test_non_b2_timeouts_and_unknown_limit_stay_lookup_only(setup):
    base = setup.base
    for ticker, status in zip(setup.tickers[:3], ("CORE_UNISSUED_TIMEOUT", "A_UNISSUED_TIMEOUT", "B_UNISSUED_TIMEOUT")):
        base.omitted[ticker] = {"status": status}
    base.terminal["child_binding"]["limitation_subjects"] = [setup.tickers[-1], "HEALTHY"]
    base.rows = [{"ticker": t, "preopen": {"security": {"ticker": t, "canonical_security_id": "SEC-" + t,
                 "canonical_company_id": "ISS-" + t, "company_name": t}}} for t in base.subjects]
    lookup = preopen_roster.query_rows(base)
    assert [r["ticker"] for r in lookup] == list(base.subjects)
    assert all(r["preopen"]["security"]["canonical_company_id"] == "ISS-" + r["ticker"] for r in lookup)
    _, report = setup.complete(setup.prepare())
    assert not report["planned"] and not setup.calls


def test_reserved_only_unknown_and_other_tickers_continue(setup):
    plan=setup.prepare()
    identity=plan.frozen["candidates"][0]; ticker=identity["ticker"]
    d=supplement._outcome_path(plan,ticker)
    durable_json(d/"intent.json",supplement._row_intent(plan,identity))
    rows, report=setup.complete(plan)
    assert rows[ticker]["status"]=="OUTCOME_UNKNOWN" and ticker not in setup.calls
    assert report["unknown"]==1 and report["reserved"]==4 and len(setup.calls)==3


def test_completed_worker_raw_recovered_offline_after_admission_closed(setup, monkeypatch, tmp_path):
    plan = setup.prepare()
    identity = plan.frozen["candidates"][0]
    ticker = identity["ticker"]
    attempt = supplement._outcome_path(plan, ticker)
    durable_json(attempt / "intent.json", supplement._row_intent(plan, identity))
    recovery_root = tmp_path / "existing-worker-directory"

    def recover(request, auth, *, directory, runtime_root, invocation_run_id, current_binding):
        assert directory == attempt / "execution"
        assert runtime_root == recovery_root and invocation_run_id == plan.frozen["invocation_run_id"]
        return {"text": ticker, "status": "PASS"}

    def observed(root, run_id, symbol):
        assert (root, run_id, symbol) == (recovery_root, plan.frozen["invocation_run_id"], ticker)
        return {"worker_dispatched": True, "cli_started": True}

    monkeypatch.setattr(production_b2_execution, "recover_saved_b2", recover)
    monkeypatch.setattr(production_model_transport, "saved_b2_observation", observed)
    rows, report = asyncio.run(supplement.complete_supplement(
        plan, clock=lambda: plan.window.collection_end, runtime=None,
        unavailable="INSUFFICIENT_PREPARATION_WINDOW", recovery_root=recovery_root,
    ))
    assert rows[ticker]["status"] == "RENDERED_COMPLETED" and not setup.calls
    assert report["model_calls"] == report["cli_started_observed"] == 1
    assert report["evidence"][ticker]["accepted_sha256"] == digest({"text": ticker, "status": "PASS"})
    assert report["deferred"] == len(setup.tickers)
    assert rows['CORE']['status'] == 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'


def test_timeout_semantic_failure_and_render_reject_do_not_block_peers(setup):
    plan=setup.prepare()
    a,b,c,d=list(plan.contexts)
    setup.behavior.update({a:ModelTransportError("TRANSPORT_TIMEOUT"),b:SemanticReject("fixture"),c:"render-reject"})
    rows, report=setup.complete(plan)
    assert setup.calls==[a,b,c,d]
    assert [rows[t]["status"] for t in setup.calls]==["TRANSPORT_TIMEOUT","SEMANTIC_REJECT","RENDER_REJECTED","RENDERED_COMPLETED"]
    assert report["model_accepted"]==2 and report["rendered_completed"]==1 and report["failed"]==3


@pytest.mark.parametrize("code", ["MODEL_AUTHENTICATION_FAILED","MODEL_ENTITLEMENT_OR_QUOTA_UNAVAILABLE","MODEL_WORKSPACE_MISMATCH"])
def test_common_failure_stops_following_and_stays_stopped_on_restart(setup,code):
    p=setup.prepare()
    first=next(iter(p.contexts)); setup.behavior[first]=ModelTransportError(code)
    for _ in range(2):
        _, report=setup.complete(p)
        assert report["failed"]==1 and report["deferred"]==4
    assert setup.calls==[first]


@pytest.mark.parametrize("spare, calls", [(630,4),(629.999,0)])
def test_each_ticker_must_have_full_window_at_admission(setup, spare, calls):
    setup.window.collection_end=START+timedelta(seconds=spare)
    _, report=setup.complete(setup.prepare())
    assert report["reserved"]==report["model_calls"]==calls and report["deferred"]==5-calls


def test_window_rechecked_after_each_result(setup):
    p=setup.prepare()
    first=next(iter(p.contexts))
    setup.behavior[first]=lambda: setup.now.__setitem__(0,setup.window.collection_end-timedelta(seconds=600))
    rows, report=setup.complete(p)
    assert setup.calls==[first] and report["reserved"]==1 and report["deferred"]==4
    assert all(rows[t]["status"]=="INSUFFICIENT_PREPARATION_WINDOW" for t in setup.tickers if t!=first)


def test_lease_busy_no_intents_and_prior_time_deferral_order(setup):
    prior=setup.opening.with_name("2026-11-30")/"supplement-status.json"
    durable_json(prior,{"statuses":{"GAMMA":"INSUFFICIENT_PREPARATION_WINDOW","BETA":"TRANSPORT_TIMEOUT"}})
    p=setup.prepare()
    assert list(p.contexts)[:2]==["GAMMA","BETA"]
    _, report=setup.complete(p,unavailable="LOCK_BUSY")
    assert not setup.calls and report["reserved"]==0 and report["deferred"]==5


def test_changed_base_does_not_grant_another_attempt(setup):
    p=setup.prepare()
    setup.complete(p)
    setup.base.terminal["changed"]=True
    rows, report=setup.complete(setup.prepare())
    assert len(setup.calls)==4 and report["planned"]==0
    assert {rows[t]["status"] for t in setup.tickers}=={"BASE_REQUEST_CONTRACT_INCOMPATIBLE"}
    assert rows['CORE']['status'] == 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'


@pytest.mark.parametrize("group_reaped", [False, None])
def test_unconfirmed_worker_stops_opening_independent_of_failed_candidate_context(setup, group_reaped):
    plan = setup.prepare()
    first, *later = plan.contexts
    setup.observations[first] = {"worker_group_reaped": group_reaped, "worker_reaped": True}
    setup.behavior[first] = ModelTransportError("TRANSPORT_TIMEOUT")
    rows, report = setup.complete(plan)
    assert setup.calls == [first]
    assert rows[first]["status"] == "TRANSPORT_TIMEOUT"
    assert all(rows[t]["status"] == "WORKER_GROUP_CLEANUP_UNCONFIRMED" for t in later)
    assert report["reserved"] == report["model_calls"] == report["failed"] == 1
    assert report["deferred"] == len(later) + 1
    source = supplement._outcome_path(plan, first) / "outcome.json"
    outcome = load_json(source)
    assert outcome["observation"]["worker_group_reaped"] is group_reaped
    assert outcome["observation"]["worker_reaped"] is True
    assert report["dispatch_stop"]["original_status"] == outcome["status"]

    # Prior outcome and its context can both be unavailable on a later entry.
    source.unlink()
    setup.behavior[first] = ValueError("BASE_RENDER_INPUT_UNAVAILABLE")
    again, resumed = setup.complete(setup.prepare())
    assert resumed["dispatch_stop"] == report["dispatch_stop"]
    assert resumed["model_calls"] == 1 and setup.calls == [first]
    assert again[first]["status"] == "TRANSPORT_TIMEOUT"
    assert all(again[t]["status"] == "WORKER_GROUP_CLEANUP_UNCONFIRMED" for t in later)


def test_armed_group_survives_interruption_before_outcome(setup, monkeypatch):
    plan = setup.prepare()
    first, *later = plan.contexts
    setup.behavior[first] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        setup.complete(plan)
    monkeypatch.setattr(production_model_transport, "saved_b2_observation",
                        lambda *args: {"worker_dispatched": False, "cli_started": False})
    # Absence of a worker directory alone is not a positively observed final receipt.
    rows, report = setup.complete(setup.prepare())
    assert setup.calls == [first] and rows[first]["status"] == "OUTCOME_UNKNOWN"
    assert all(rows[t]["status"] == "WORKER_GROUP_CLEANUP_UNCONFIRMED" for t in later)
    assert report["dispatch_stop"]["original_status"] == "OUTCOME_UNKNOWN"


def test_confirmed_group_during_restart_permits_saved_recovery_and_peer_dispatch(setup, monkeypatch):
    plan = setup.prepare()
    first = next(iter(plan.contexts))
    real_save = supplement._save_outcome

    def interrupt_after_cleanup(directory, *args, **kwargs):
        raise InterruptedError("between observed cleanup and outcome")

    monkeypatch.setattr(supplement, "_save_outcome", interrupt_after_cleanup)
    with pytest.raises(InterruptedError):
        setup.complete(plan)
    assert setup.calls == [first]
    monkeypatch.setattr(supplement, "_save_outcome", real_save)
    rows, _ = setup.complete(setup.prepare())
    assert setup.calls == list(plan.contexts)
    assert all(rows[t]["status"] == "RENDERED_COMPLETED" for t in setup.tickers)
    assert rows['CORE']['status'] == 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'


def test_stopped_opening_can_reuse_accepted_without_peer_dispatch(setup):
    plan = setup.prepare()
    first, *later = plan.contexts
    setup.observations[first] = {"worker_group_reaped": None}
    initial, _ = setup.complete(plan)
    rows, report = setup.complete(setup.prepare())
    assert rows == initial and rows[first]["status"] == "RENDERED_COMPLETED"
    assert all(rows[t]["status"] == "WORKER_GROUP_CLEANUP_UNCONFIRMED" for t in later)
    assert report["rendered_completed"] == report["model_accepted"] == 1
    assert setup.calls == [first]


def test_restored_armed_guard_uses_bound_positive_exit_observation(setup, monkeypatch):
    plan = setup.prepare()
    first, *later = plan.contexts
    setup.behavior[first] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        setup.complete(plan)
    def recovered(root, run_id, ticker):
        if ticker != first:
            return {}
        return dict(invocation=run_id + "-" + "a"*32, worker_dispatched=True, worker_group_reaped=True,
                    cli_started=True, worker_group_checked_at=START.isoformat())
    monkeypatch.setattr(production_model_transport, "saved_b2_observation", recovered)
    rows, report = setup.complete(setup.prepare())
    assert setup.calls == [first, *later] and "dispatch_stop" not in report
    assert rows[first]["status"] == "OUTCOME_UNKNOWN"
    assert report["rendered_completed"] == len(later)


def test_monitoring_only_current_unchanged_members_reach_supplement(setup, tmp_path):
    plan=supplement.prepare_supplement(setup.opening,"us",setup.window,setup.base,tmp_path,
                                       current_subjects=("BETA","HEALTHY","NEWX"))
    assert set(plan.contexts)=={"BETA"}
    setup.complete(plan)
    assert setup.calls==["BETA"]
