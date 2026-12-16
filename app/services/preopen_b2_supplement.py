"""Complete a saved, timed-out B2 once per opening and ticker under the opening lock."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
import re
import uuid

from app.services.production_b2_execution import ModelTransportError, SemanticReject, execute_b2
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest

_WINDOW = "INSUFFICIENT_PREPARATION_WINDOW"
_INCOMPATIBLE = "BASE_REQUEST_CONTRACT_INCOMPATIBLE"
_UNAVAILABLE = "BASE_RENDER_INPUT_UNAVAILABLE"
_COMPLETE = "RENDERED_COMPLETED"
_GROUP_STOP = "WORKER_GROUP_CLEANUP_UNCONFIRMED"
_COMMON = {"MODEL_ENTITLEMENT_OR_QUOTA_UNAVAILABLE", "MODEL_AUTHENTICATION_FAILED",
           "MODEL_WORKSPACE_MISMATCH", "SUBSCRIPTION_QUOTA_ENTITLEMENT"}
_FAILURES = {"TRANSPORT_FAILURE", "TRANSPORT_TIMEOUT", "SEMANTIC_REJECT", "RENDER_REJECTED"} | _COMMON


@dataclass
class SupplementPlan:
    opening: Path
    window: object
    base: object
    frozen: dict
    contexts: dict
    statuses: dict
    recovery: dict = field(default_factory=dict)


def _candidate_order(opening, subjects, tickers):
    """Last opening's time deferrals, then consecutive unfinished openings, then a rotating tie."""
    previous = sorted((p for p in opening.parent.glob("????-??-??") if p.name < opening.name), reverse=True)
    streak = dict.fromkeys(tickers, 0)
    continuing = set(tickers)
    deferred = set()
    for i, path in enumerate(previous):
        report = plain_path(path / "supplement-status.json")
        if not report.exists():
            break
        try:
            history = load_json(report)["statuses"]
            if not isinstance(history, dict):
                break
        except (OSError, ValueError, TypeError, KeyError):
            break  # Optional scheduling history confers no right to dispatch.
        continuing &= {t for t, status in history.items() if status != _COMPLETE}
        if not continuing:
            break
        if i == 0:
            deferred = {t for t in continuing if history[t] == _WINDOW}
        for t in continuing:
            streak[t] += 1
    offset = date.fromisoformat(opening.name).toordinal() % len(subjects)
    tie = {t: (i-offset) % len(subjects) for i, t in enumerate(subjects)}
    return sorted(tickers, key=lambda t: (t not in deferred, -streak[t], tie[t]))


def _identity(context):
    auth = context.authorization
    return dict(ticker=auth.ticker, request_sha256=auth.request_sha256, prompt_sha256=auth.prompt_sha256,
                schema_sha256=auth.schema_sha256, authority_sha256=auth.authority_sha256,
                auth_sha256=digest(auth.model_dump(mode="json")), render_context_sha256=context.descriptor_sha256)


def prepare_supplement(opening, market, window, base, run_root, *, now=None, current_subjects=None):
    """Recover and verify optional inputs before taking model capacity; freeze M and order."""
    from app.services.stock_render_context import load_saved_render_context

    plan = SupplementPlan(opening, window, base, {}, {}, {})
    if (not base.is_current or base.status != "PARTIAL" or not base.terminal
            or not base.terminal.get("child_binding", {}).get("include_summary")):
        return plan
    from app.services.preopen_recovery_plan import (
        CONTINUATION_UNAVAILABLE, INTEGRATED_CONTINUATION_UNAVAILABLE, NO_SAVED_REQUEST, recovery_eligibility,
    )
    from app.services.analysis_topology import INTEGRATED, LEGACY
    integrated = base.terminal['child_binding'].get('analysis_topology', LEGACY) == INTEGRATED
    plan.recovery = recovery_eligibility(base, window, now=now)
    for ticker, row in plan.recovery['subjects'].items():
        if current_subjects is not None and ticker not in current_subjects:
            continue
        if integrated:
            plan.statuses[ticker] = INTEGRATED_CONTINUATION_UNAVAILABLE
        elif row['earliest_missing_stage'] != 'B2':
            plan.statuses[ticker] = CONTINUATION_UNAVAILABLE
        elif row['original_status'] != 'B2_UNISSUED_TIMEOUT':
            plan.statuses[ticker] = NO_SAVED_REQUEST
    # A diagnostic does not become part of the immutable B2 authorization or
    # consume an opening reservation. It can be refreshed after a later read.
    durable_json(plain_path(opening/'recovery-eligibility.json'), plan.recovery)
    if integrated:
        return plan  # A derived B2 view never enters the saved B2 executor.
    limited = set(base.terminal["child_binding"].get("limitation_subjects", ()))
    tickers = [t for t in base.subjects if t not in limited and base.omitted.get(t, {}).get("status") == "B2_UNISSUED_TIMEOUT"
               and (current_subjects is None or t in current_subjects)]
    if not tickers:
        return plan
    path = plain_path(opening / "supplement-plan.json")
    envelope = dict(contract="preopen-b2-candidate-order-v1", opening_session=window.opening_session.isoformat(),
                    market=market, base_generation_id=base.generation_id, source_generation_id=base.source_generation_id,
                    base_terminal_sha256=digest(base.terminal), base_cutoff=base.cutoff.isoformat())
    prior = None
    if path.exists():
        try:
            prior = load_json(path)
            if any(prior[k] != v for k, v in envelope.items()) or not isinstance(prior["candidates"], list):
                raise ValueError("opening_plan_drift")
            if not re.fullmatch(r"preopen-[a-f0-9]{32}", prior["invocation_run_id"]):
                raise ValueError("opening_invocation_drift")
            order = [r["ticker"] for r in prior["candidates"]]
            excluded = prior["ineligible"]
            if (len(order) != len(set(order)) or set(order) - set(tickers)
                    or set(excluded) != set(tickers) - set(order) or set(excluded.values()) - {_INCOMPATIBLE, _UNAVAILABLE}):
                raise ValueError("opening_plan_roster_drift")
        except (OSError, ValueError, KeyError, TypeError):
            plan.statuses.update(dict.fromkeys(tickers, _INCOMPATIBLE))
            return plan
    else:
        order = _candidate_order(opening, base.subjects, tickers)
    cache = opening.parent.parent.parent / "render-contexts" / envelope["base_terminal_sha256"]
    identities = []
    for i, ticker in enumerate(order):
        try:
            expected = prior["candidates"][i] if prior else {}
            ctx = load_saved_render_context(run_root=run_root, base=base, ticker=ticker, cache_root=plain_path(cache),
                                           expected_descriptor_sha256=expected.get("render_context_sha256"))
            row = _identity(ctx)
            if row["ticker"] != ticker or (prior and expected != row):
                raise ValueError(_INCOMPATIBLE)
        except (OSError, ValueError, IndexError, TypeError, KeyError, RuntimeError) as exc:
            plan.statuses[ticker] = _INCOMPATIBLE if str(exc) == _INCOMPATIBLE else _UNAVAILABLE
            continue
        identities.append(row)
        plan.contexts[ticker] = ctx
    if prior:
        plan.frozen = prior
        plan.statuses.update(excluded)
    else:
        plan.frozen = dict(**envelope, invocation_run_id="preopen-"+uuid.uuid4().hex, candidates=identities,
                           ineligible={t:s for t,s in plan.statuses.items() if t in tickers})
        durable_json(path, plan.frozen, exclusive=True)
    return plan


def _outcome_path(plan, ticker):
    # Hash the literal ticker so separators and case-sensitive exchange symbols
    # cannot collide or escape the hard opening/ticker guard.
    return plain_path(plan.opening / "b2" / digest(ticker))


def _row_intent(plan, identity):
    return dict(market=plan.frozen["market"], opening_session=plan.frozen["opening_session"], **identity,
                plan_sha256=digest(plan.frozen), invocation_run_id=plan.frozen["invocation_run_id"],
                base_generation_id=plan.frozen["base_generation_id"],
                source_generation_id=plan.frozen["source_generation_id"])


def _error_status(exc):
    if isinstance(exc, SemanticReject):
        return "SEMANTIC_REJECT"
    for observed in (str(exc), getattr(exc, "diagnosis", None)):
        if isinstance(observed, str) and observed in _COMMON:
            return observed
    if str(exc) == _WINDOW:
        return _WINDOW
    if str(exc) == "TRANSPORT_TIMEOUT":
        return "TRANSPORT_TIMEOUT"
    if isinstance(exc, TimeoutError) or str(exc) == "RECONCILIATION_REQUIRED":
        return "OUTCOME_UNKNOWN"
    return "TRANSPORT_FAILURE"


def _finish(plan, ctx, accepted):
    from app.services.preopen_briefing import validate_supplement_detail
    from app.services.stock_render_context import finish_saved_render_context

    try:
        message = finish_saved_render_context(ctx, accepted)
        validate_supplement_detail(plan.frozen["market"], plan.base, ctx.authorization.ticker, message)
        return _COMPLETE, message
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError):
        return "RENDER_REJECTED", None


def _save_outcome(directory, intent, status, completed_at, observation, accepted=None, message=None):
    row = dict(intent_sha256=digest(intent), status=status, completed_at=completed_at,
               observation=observation, accepted_sha256=digest(accepted) if accepted else None,
               stock_message_sha256=digest(message) if message else None)
    durable_json(directory / "outcome.json", row, exclusive=True)
    return row


def _resume(plan, ctx, directory, intent, clock, observation, recovery_root):
    """A reservation consumes the chance even when the worker left no proof."""
    from app.services.production_b2_execution import recover_saved_b2

    result = None
    accepted = None
    message = None
    try:
        if load_json(directory / "intent.json") != intent:
            raise ValueError("opening_intent_scope_drift")
        path = plain_path(directory / "outcome.json")
        if path.exists():
            result = load_json(path)
            if result["intent_sha256"] != digest(intent):
                raise ValueError("opening_outcome_binding_drift")
            if result["accepted_sha256"] is None:
                if result["status"] not in (_FAILURES | {"OUTCOME_UNKNOWN", _WINDOW}) or result["stock_message_sha256"] is not None:
                    raise ValueError("opening_outcome_status_drift")
                return result, None
        accepted = recover_saved_b2(ctx.request, ctx.authorization, current_binding=ctx.current_binding,
                                     directory=directory / "execution",
                                     runtime_root=recovery_root,
                                     invocation_run_id=intent["invocation_run_id"])
        status, message = _finish(plan, ctx, accepted)
        if result is not None:
            if (result["accepted_sha256"] != digest(accepted) or result["status"] != status
                    or result["stock_message_sha256"] != (digest(message) if message else None)):
                raise ValueError("opening_accepted_result_drift")
            return result, message
        return _save_outcome(directory, intent, status, clock().isoformat(), observation, accepted, message), message
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError):
        return dict(status="OUTCOME_UNKNOWN", accepted_sha256=None, completed_at=None, observation=observation), None


def _group_confirmed(observation):
    return observation.get("worker_dispatched") is False or observation.get("worker_group_reaped") is True


def _stop_dispatch(path, pending, status, observation):
    stop = dict(pending, state=_GROUP_STOP, original_status=status,
                worker_dispatched=observation.get("worker_dispatched"), cli_started=observation.get("cli_started"),
                worker_group_reaped=observation.get("worker_group_reaped"),
                worker_group_checked_at=observation.get("worker_group_checked_at"),
                transport_error_code=observation.get("transport_error_code"))
    durable_json(path, stop)
    return stop


def _prior_group_stop(path, frozen, observe):
    if not path.exists():
        return None
    try:
        guard = load_json(path)
        ticker = guard["ticker"]
        if (guard["plan_sha256"] != digest(frozen)
                or ticker not in {item["ticker"] for item in frozen["candidates"]}):
            raise ValueError("opening_worker_scope_drift")
        if guard["state"] == _GROUP_STOP:
            return guard
        if guard["state"] != "IN_FLIGHT":
            raise ValueError("opening_worker_state_drift")
        observation = observe(ticker)
        # A missing runtime directory or journal cannot clear an armed guard.
        # The verified final observation carries the actual invocation identity.
        if observation.get("invocation") and _group_confirmed(observation):
            path.unlink()
            return None
        if not observation.get("invocation") and observation.get("worker_dispatched") is False:
            observation = {}  # No journal is available to attest that a worker never started.
        original_status = observation.get("transport_error_code")
        if original_status not in _FAILURES:
            original_status = "OUTCOME_UNKNOWN"
        return _stop_dispatch(path, guard, original_status, observation)
    except (OSError, ValueError, KeyError, TypeError):
        return {"state": _GROUP_STOP, "original_status": "OUTCOME_UNKNOWN"}


async def complete_supplement(plan, *, clock, runtime, unavailable=None, recovery_root=None):
    """Run admitted candidates sequentially within the caller's existing shared lease."""
    from app.services.production_model_transport import saved_b2_observation, saved_b2_transport

    frozen = plan.frozen
    rows = {t: dict(status=s, **({"recovery": plan.recovery["subjects"][t]}
             if t in plan.recovery.get("subjects", {}) else {})) for t, s in plan.statuses.items()}
    counters = dict(planned=len(frozen.get("candidates", [])), reserved=0, worker_dispatched=0,
                    worker_dispatch_unobserved=0, cli_started_observed=0, model_accepted=0, rendered_completed=0)
    transport = None
    blocked = unavailable
    evidence = {}
    if recovery_root is None and runtime is not None:
        recovery_root = runtime.get("runtime_root")

    def local_observation(ticker):
        if recovery_root is not None:
            try:
                return saved_b2_observation(recovery_root, frozen["invocation_run_id"], ticker)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return {}

    guard_path = plain_path(plan.opening / "supplement-worker.json")
    opening_stop = _prior_group_stop(guard_path, frozen, local_observation)
    if opening_stop:
        blocked = _GROUP_STOP

    for identity in frozen.get("candidates", []):
        ticker = identity["ticker"]
        directory = _outcome_path(plan, ticker)
        reserved = plain_path(directory / "intent.json").exists()
        ctx = plan.contexts.get(ticker)
        if ctx is None:
            if reserved:
                witness = local_observation(ticker)
                if opening_stop and opening_stop.get("ticker") == ticker:
                    witness = opening_stop
                    if opening_stop.get("original_status") in _FAILURES:
                        rows[ticker] = dict(status=opening_stop["original_status"])
                counters["reserved"] += 1
                counters["worker_dispatched"] += witness.get("worker_dispatched_count", int(witness.get("worker_dispatched") is True))
                counters["worker_dispatch_unobserved"] += witness.get("worker_dispatch_unobserved_count", int(witness.get("worker_dispatched") is None))
                counters["cli_started_observed"] += witness.get("cli_started_count", int(witness.get("cli_started") is True))
            continue
        intent = _row_intent(plan, identity)
        message = None
        if reserved:
            observation = local_observation(ticker)
            affected = opening_stop and opening_stop.get("ticker") == ticker
            if affected and not observation.get("invocation"):
                observation = {k: opening_stop.get(k) for k in ("worker_dispatched", "cli_started", "worker_group_reaped")}
            result, message = _resume(plan, ctx, directory, intent, clock, observation, recovery_root)
            if affected and result["status"] == "OUTCOME_UNKNOWN" and opening_stop.get("original_status") in _FAILURES:
                result["status"] = opening_stop["original_status"]
        else:
            if not blocked and transport is None:
                try:
                    if not runtime:
                        raise ValueError("binding_unavailable")
                    if len(plan.contexts) != len(frozen["candidates"]):
                        raise ValueError("frozen_plan_inputs_missing")
                    transport = saved_b2_transport(
                        **runtime, market=frozen["market"], opening_session=frozen["opening_session"],
                        invocation_run_id=frozen["invocation_run_id"], base_terminal_sha256=frozen["base_terminal_sha256"],
                        candidates=[(c.request, c.authorization, c.current_binding) for c in plan.contexts.values()],
                        collection_end=plan.window.collection_end)
                except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                    blocked = "MODEL_BINDING_UNAVAILABLE"
            if blocked:
                rows[ticker] = dict(status=blocked)
                continue
            if clock() + timedelta(seconds=ctx.authorization.timeout_seconds + 30 +
                    (15 if ctx.authorization.timeout_seconds == 300 and transport.total else 0)) > plan.window.collection_end:
                rows[ticker] = dict(status=_WINDOW)
                continue
            durable_json(directory / "intent.json", intent, exclusive=True)
            # This single opening-wide record spans spawn, cancellation and outcome writes.
            # The opening lock serializes all candidates and all recipients.
            pending = dict(ticker=ticker, plan_sha256=intent["plan_sha256"], state="IN_FLIGHT")
            durable_json(guard_path, pending, exclusive=True)
            accepted = None
            try:
                accepted = await execute_b2(ctx.request, ctx.authorization, current_binding=ctx.current_binding,
                                            transport=transport, directory=directory / "execution")
            except (ModelTransportError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                status = _error_status(exc)
            else:
                status, message = _finish(plan, ctx, accepted)
            # Transport initializes this slot before spawn. Absence on a returned
            # call means execute_b2 stopped at its original input preflight.
            observation = local_observation(ticker) or transport.observations.get(ticker, {"worker_dispatched": False})
            if _group_confirmed(observation):
                guard_path.unlink()
            else:
                opening_stop = _stop_dispatch(guard_path, pending, status, observation)
                blocked = _GROUP_STOP
            result = _save_outcome(directory, intent, status, clock().isoformat(), observation, accepted, message)
        status = result["status"]
        if status in _COMMON and not opening_stop:
            blocked = "COMMON_MODEL_FAILURE"
        row = dict(status=status, completed_at=result["completed_at"])
        if message:
            row["message"] = message
        rows[ticker] = row
        observation = result["observation"] or {}
        evidence[ticker] = dict(intent_sha256=digest(intent), accepted_sha256=result["accepted_sha256"],
                                stock_message_sha256=result.get("stock_message_sha256"),
                                render_context_sha256=identity["render_context_sha256"],
                                request_sha256=identity["request_sha256"],
                                completed_at=result["completed_at"],
                                observation_sha256=digest(observation) if observation else None)
        counters["reserved"] += 1
        counters["worker_dispatched"] += observation.get("worker_dispatched_count", int(observation.get("worker_dispatched") is True))
        counters["worker_dispatch_unobserved"] += observation.get("worker_dispatch_unobserved_count", int(observation.get("worker_dispatched") is None))
        counters["cli_started_observed"] += observation.get("cli_started_count", int(observation.get("cli_started") is True))
        counters["model_accepted"] += int(result["accepted_sha256"] is not None)
        counters["rendered_completed"] += int(message is not None)
    statuses = {t: r["status"] for t, r in rows.items()}
    report = dict(**counters, statuses=statuses, evidence=evidence, model_calls=counters["worker_dispatched"],
                  recovery_eligibility=plan.recovery,
                  failed=sum(s in _FAILURES for s in statuses.values()), unknown=sum(s == "OUTCOME_UNKNOWN" for s in statuses.values()),
                  deferred=sum(s != _COMPLETE and s != "OUTCOME_UNKNOWN" and s not in _FAILURES for s in statuses.values()),
                  invocation_run_id=frozen.get("invocation_run_id"),
                  plan_sha256=digest(frozen) if frozen else None)
    if opening_stop:
        report["dispatch_stop"] = opening_stop
    durable_json(plain_path(plan.opening / "supplement-status.json"), report)
    return rows, report
