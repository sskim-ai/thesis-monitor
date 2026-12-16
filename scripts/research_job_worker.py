"""Run and publish local operator-approved research through the existing worker."""
import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
from functools import partial
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
from threading import Event
from tempfile import mkdtemp

from app.services.common_research_policy import (COMMON_ENGINE, QUEUE_APPROVAL, STANDING_RESEARCH,
    standing_deadline, execution_fields)
from app.services.dated_research_model import build_prompt, digest, encoded, validate_output
from app.services.on_demand_research import _cutoff
from app.services.research_artifact_budget import plain_path
from app.services.research_holder_context import bound_holder_context
from app.services.research_jobs import REQUEST_ID, ResearchJobs, private_file
from app.services.research_schedule_priority import protected_boundary
from app.services.stock_chart_saved_research import load_saved_research, read_pinned
from app.services.unified_run_artifacts import durable_bytes, durable_json
from scripts.on_demand_research_execution import REFERENCE, _common_dispatch_start, compile_plan, execute
from scripts.research_citation_recovery import prepare_child, verify_child
from scripts.research_execution_request import (
    confirm_operator_scope, confirm_research_plan, dispatch_approved_plan, execution_blocker, owned_research_shared_lease,
)
from scripts.stage_research_publication import stage_publication

UNVERIFIED_OUTCOME = "EXECUTION_OUTCOME_UNVERIFIED"
DISPATCH_RECEIPT = "ACTIVE_RESEARCH_DISPATCH.json"
RECONCILIATION_REQUIRED = "EXECUTION_RECONCILIATION_REQUIRED"
_QUEUE_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)
_WAIT_TO_RECONCILE = object()


def _bound_result(jobs, record, admitted_sha):
    request = record["execution"]
    plan = compile_plan(request, output=jobs.runs)
    if digest(encoded(plan)) != admitted_sha:
        raise ValueError("research_job_execution_scope_changed")
    root = jobs.runs / request["run_id"]
    result = json.loads(private_file(root / "RESULT.json"))
    from app.services.common_research_policy import COMMON_ENGINE

    if plan.get("engine_version") == COMMON_ENGINE:
        from scripts.common_research_execution import recover_completed_common_research

        if (result["status"] != "ACCEPTED_RESEARCH" or result["plan_sha256"] != admitted_sha
                or result != recover_completed_common_research(request, plan=plan, root=root)):
            raise ValueError("accepted_common_research_result_changed")
        catalog_pin = result["catalog"]
        entry = read_pinned(catalog_pin)["research"][request["ticker"]][request["run_id"]]
        return catalog_pin, entry
    recovery = request.get("citation_recovery")
    blind_invocations = 0 if recovery else 1
    if (result["status"] != "ACCEPTED_RESEARCH" or result["plan_sha256"] != admitted_sha
            or result["ticker"] != request["ticker"] or result["model_invocations"] != blind_invocations + 1
            or result["NO_SEND"] is not True or result["monitoring_registration"] != "NOT_EXECUTED"
            or type(result["financial_http"]) is not int
            or not 0 <= result["financial_http"] <= sum(plan["maximum_provider_physical_http"].values())):
        raise ValueError("accepted_original_execution_required")
    stages = result["model"]["stages"]
    if len(stages)!=2 or [(stage["stage"],stage["accepted"],stage["wrapper_invocations"]) for stage in stages] != [
            ("BLIND",True,blind_invocations),("ADJUDICATION",True,1)]:
        raise ValueError("two_independently_accepted_model_stages_required")
    catalog_pin = result["catalog"]
    if plain_path(Path(catalog_pin["path"])) != root / "CATALOG.json":
        raise ValueError("job_catalog_path_mismatch")
    catalog = read_pinned(catalog_pin)
    ticker, ref = request["ticker"], request["run_id"]
    entry = catalog["research"][ticker][ref]
    if catalog["research"] != {ticker:{ref:entry}}:
        raise ValueError("accepted_catalog_generation_scope_mismatch")
    source, final, stock = load_saved_research(entry, ticker)
    view, binding = source["research_view"], source["source_binding"]
    if (source["research_request_scope"] != {k: request[k] for k in ("ticker","market","exchange","analysis_as_of")}
            or view["market"] != request["market"] or _cutoff(final["as_of"]) != _cutoff(request["analysis_as_of"])
            or bool(stock) != bool(request.get("stock_receipt"))):
        raise ValueError("accepted_research_subject_cutoff_or_stock_changed")
    if stock and digest(encoded(stock)) != request["stock_receipt_sha256"]:
        raise ValueError("accepted_research_stock_bytes_changed")
    personal = bound_holder_context(request, stock)
    if (source.get("research_context") != request.get("research_personal_context")
            or source.get("holder_context") != personal):
        raise ValueError("accepted_personal_context_binding_changed")
    args = dict(stock_chart_receipt=stock, analysis_as_of=request["analysis_as_of"]) if stock else {}
    blind_path = root / "model/BLIND/response.json"
    adj_path = root / "model/ADJUDICATION/response.json"
    if plain_path(Path(entry["accepted"]["path"])) != adj_path:
        raise ValueError("accepted_research_model_path_changed")
    adj_raw = private_file(adj_path)
    if digest(adj_raw) != stages[1]["response_sha256"]:
        raise ValueError("accepted_research_original_model_bytes_changed")
    if recovery:
        prepared,effective = verify_child(jobs,request)
        if (result["financial_http"] != 0 or source.get("citation_recovery") != recovery
                or stages[0].get("raw_accepted") is not False
                or stages[0].get("acceptance_status") != "RECONSTRUCTED_EFFECTIVE_BLIND"
                or stages[0]["response_sha256"] != recovery["derived_sha"]
                or json.loads(private_file(root/"model/citation_recovery.json")) != recovery
                or private_file(root/"model/effective_blind.json") != effective.raw
                or view != prepared.view or binding != prepared.binding or stock != prepared.receipt):
            raise ValueError("accepted_research_citation_lineage_mismatch")
        blind = effective.response
        binding = dict(binding,citation_recovery=recovery)
    else:
        blind_raw = private_file(blind_path)
        if digest(blind_raw) != stages[0]["response_sha256"]:
            raise ValueError("accepted_research_original_model_bytes_changed")
        _, _, refs = build_prompt(view,binding,stage="BLIND",**args)
        blind = validate_output(blind_raw,view=view,binding=binding,stage="BLIND",catalog=refs)
    personal_args = {"personal_context": personal} if personal is not None else {}
    prompt,schema,refs = build_prompt(view,binding,stage="ADJUDICATION",prior=blind,**args,**personal_args)
    if recovery or personal is not None:
        inputs = adj_path.parent / "input"
        schema_raw = encoded(schema)
        expected_input = dict(prompt_sha256=digest(prompt), schema_sha256=digest(schema_raw))
        if (result["plan"] != plan or any(stages[1].get(key) != value for key, value in expected_input.items())
                or private_file(inputs / "prompt.txt") != prompt
                or private_file(inputs / "schema.json") != schema_raw):
            raise ValueError("recovery_adjudication_input_changed" if recovery else "personal_adjudication_input_changed")
        if personal is not None and source["holder_adjudication"] != dict(expected_input, accepted_blind=blind):
            raise ValueError("accepted_personal_adjudication_binding_changed")
    if personal is not None:
        personal_args["prior"] = blind
    if validate_output(adj_raw,view=view,binding=binding,stage="ADJUDICATION",catalog=refs,**personal_args) != final:
        raise ValueError("accepted_adjudication_changed_after_validation")
    return catalog_pin, entry


def publish_result(jobs, record, admitted_sha):
    candidate, origin = _bound_result(jobs, record, admitted_sha)
    ticker, reference = record["selection"]["ticker"], record["public"]["research_reference"]
    current, base = jobs.catalog_snapshot(strict=True)
    if existing := current["research"].get(ticker, {}).get(reference):
        load_saved_research(existing,ticker)
        if {k: v and v["sha256"] for k,v in existing.items()} != {k:v and v["sha256"] for k,v in origin.items()}:
            raise ValueError("catalog_existing_generation_conflict")
        return
    staging = Path(mkdtemp(prefix=reference + "-",dir=jobs.publications)) / "catalog"
    staged = stage_publication(base=base, addition=candidate, ticker=ticker, generation=reference, destination=staging)
    raw = private_file(Path(staged["staged_catalog"]["path"]))
    if digest(raw) != staged["staged_catalog"]["sha256"] or len(raw)>2*1024**2:
        raise ValueError("staged_catalog_binding_or_capacity")
    durable_bytes(jobs.index, raw)


def _protect_schedules(jobs, request):
    starts = datetime.now(timezone.utc)
    ends = _cutoff(request["execution_window"]["ends_at"])
    if protected_boundary(jobs.policy, starts=starts, ends=ends) < ends:
        raise ResearchPriorityDeferred("protected_operating_window_conflict")


@contextmanager
def _worker_lock(jobs):
    lock = jobs.root / "worker.lock"
    with os.fdopen(os.open(lock, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600), "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ResearchWorkerBusy("one_research_job_already_running") from error
        yield


class ResearchWorkerBusy(ValueError):
    pass


class ResearchPriorityDeferred(ValueError):
    """No dispatch occurred; leave the queued request available for a later gap."""


class ResearchReconciliationRequired(ValueError):
    def __init__(self, request_id=None):
        super().__init__("previous_research_execution_outcome_unverified")
        self.request_id = request_id


class SharedResearchLease:
    """Use the already installed joint schedule lock without creating it."""

    def __init__(self, path):
        self.path = plain_path(path.absolute())
        info = self.path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("existing_shared_research_lease_required")
        self.identity = info.st_dev, info.st_ino

    @contextmanager
    def acquire(self):
        file = os.open(plain_path(self.path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(file)
            if (info.st_dev, info.st_ino) != self.identity:
                raise ValueError("shared_research_lease_identity_changed")
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                with owned_research_shared_lease(file):
                    yield True
        finally:
            os.close(file)


def _pinned_plan(jobs, record):
    if record["policy_sha256"] != digest(encoded(jobs.policy)):
        raise ValueError("research_job_local_policy_changed")
    scope = record["public"]["approval_plan"]["plan_sha256"]
    plan = compile_plan(record["execution"], output=jobs.runs)
    if digest(encoded(plan)) != scope:
        raise ValueError("research_job_plan_pin_changed")
    return plan, scope


def _publish_or_fail(jobs, record, scope, publisher):
    try:
        publisher(jobs, record, scope)
    except Exception:
        return jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=["CATALOG_PUBLICATION_FAILED"])
    return jobs.state(record, "READY", admitted_plan_sha256=scope, missing=[])


def approve_for_queue(jobs, request_id):
    """The only queue write that grants execution follows existing local consent."""
    with _worker_lock(jobs):
        return _approve_for_queue(jobs, jobs.request_record(request_id))


def _approve_for_queue(jobs, record):
    if "monitoring_registration" in record:
        raise ValueError("monitoring_registration_requires_authorized_session")
    request = record["execution"]
    if not request or jobs.read_state(record)["status"] != "APPROVAL_REQUIRED":
        return jobs.status(record["selection"])
    plan, scope = _pinned_plan(jobs, record)
    _protect_schedules(jobs, request)
    if confirm_research_plan(request, output=jobs.runs, plan=plan) != scope:
        raise ValueError("approval_references_different_research_job")
    _protect_schedules(jobs, request)
    jobs.state(record, "QUEUED", admitted_plan_sha256=scope,
               queue_approval=dict(contract=QUEUE_APPROVAL, request_sha256=plan["request_sha256"],
                                   admitted_at=datetime.now(timezone.utc).isoformat()))
    return jobs.status(record["selection"])


def _dispatch_receipt(record, scope):
    return {"request_id": record["selection"]["request_id"], "run_id": record["execution"]["run_id"],
            "admitted_plan_sha256": scope}


def _active_dispatch(jobs):
    try:
        active = json.loads(private_file(jobs.root / DISPATCH_RECEIPT))
        if not re.fullmatch(REQUEST_ID, active["request_id"]):
            raise ValueError("invalid_active_dispatch_scope")
        return active
    except FileNotFoundError:
        return None
    except _QUEUE_READ_ERRORS as error:
        raise ResearchReconciliationRequired() from error


def _clear_dispatch(jobs, record, scope):
    if active := _active_dispatch(jobs):
        if active != _dispatch_receipt(record, scope):
            raise ResearchReconciliationRequired(record["selection"]["request_id"])
        (jobs.root / DISPATCH_RECEIPT).unlink()


def _queued_jobs(jobs):
    first = datetime.min.replace(tzinfo=timezone.utc)
    if active := _active_dispatch(jobs):
        request_id = active["request_id"]
        try:
            record = jobs.request_record(request_id)
            state = jobs.read_state(record)
            if (not record.get("execution") or "monitoring_registration" in record
                    or active != _dispatch_receipt(record, state.get("admitted_plan_sha256"))):
                raise ValueError("active_dispatch_scope_changed")
        except _QUEUE_READ_ERRORS as error:
            raise ResearchReconciliationRequired(request_id) from error
        return [(False, first, request_id, record, state)]

    candidates = []
    paths = {path.stem: path for path in jobs.states.glob("*.json")}
    for path in jobs.requests.glob("*.json"):
        paths.setdefault(path.stem, None)
    for request_id, path in paths.items():
        if not re.fullmatch(REQUEST_ID, request_id):
            continue
        try:
            if path is None:
                record = jobs.request_record(request_id)
                if record.get("ingress_authority") != STANDING_RESEARCH:
                    continue
                raw_state = jobs.read_state(record)
            else:
                raw_state = json.loads(private_file(path))
            if not isinstance(raw_state["status"], str):
                raise ValueError("invalid_research_state")
            recovering = _needs_reconciliation(raw_state)
        except FileNotFoundError:
            continue
        except _QUEUE_READ_ERRORS as error:
            try:
                record = jobs.request_record(request_id)
            except _QUEUE_READ_ERRORS:
                raise ResearchReconciliationRequired(request_id) from error
            request = record.get("execution")
            if not request or "monitoring_registration" in record:
                continue
            # Canonical dispatch writes the active receipt before external work,
            # and a generation folder before the child starts. Older states lack that witness.
            run_id = request.get("run_id")
            if (request.get("engine_version") == COMMON_ENGINE and isinstance(run_id, str)
                    and REFERENCE.fullmatch(run_id) and not (jobs.runs / run_id).exists()):
                continue
            raise ResearchReconciliationRequired(request_id) from error
        try:
            admission = raw_state.get("queue_approval") or {}
            if not recovering and (raw_state.get("status") != "QUEUED" or admission.get("contract") != QUEUE_APPROVAL):
                continue
            record = jobs.request_record(request_id)
            if (not (record.get("execution") or _waiting_for_cutoff(record, raw_state)) or "monitoring_registration" in record
                    or raw_state != jobs.read_state(record)):
                raise ValueError("queued_research_scope_changed")
            admitted_at = first if recovering else _cutoff(admission["admitted_at"])
        except _QUEUE_READ_ERRORS as error:
            if recovering:
                raise ResearchReconciliationRequired(request_id) from error
            continue
        candidates.append((not recovering, admitted_at, request_id, record, raw_state))
    return sorted(candidates)


def _needs_reconciliation(state):
    return state.get("status") == "RUNNING" or (
        state.get("status") == "FAILED" and state.get("missing") in (
            [UNVERIFIED_OUTCOME], ["GENERATION_ALREADY_CLAIMED"]))


def _record_dispatch_failure(jobs, record, scope, error, *, persist=True):
    """Keep first-error evidence without exporting exception arguments or private inputs."""
    try:
        message = str(error).encode('utf-8', errors='replace')
        frames = []
        trace = error.__traceback__
        while trace is not None:
            code = trace.tb_frame.f_code
            frames.append(dict(file=Path(code.co_filename).name, function=code.co_name, line=trace.tb_lineno))
            trace = trace.tb_next
        receipt = dict(contract='tm-research-dispatch-first-error-v1',
            request_id=record['selection']['request_id'], run_id=record['execution']['run_id'],
            admitted_plan_sha256=scope, recorded_at=datetime.now(timezone.utc).isoformat(),
            exception_type=type(error).__name__, errno=error.errno if isinstance(error, OSError) else None,
            exception_message_sha256=digest(message), exception_message_bytes=len(message),
            traceback_frames=frames[-24:], NO_SEND=True)
        # Only fixed, code-owned messages are safe to include verbatim. Never persist
        # arbitrary subprocess arguments, paths, transport bodies or exception text.
        known = {'common_research_file_pin_changed', 'common_research_runtime_entry_changed',
            'common_research_release_changed', 'common_research_stderr_stream_unsettled',
            'common_research_child_failed', 'common_research_transport_changed',
            'research_common_transport_too_large', 'research_control_document_too_large',
            'common_research_lane_sequence_required', 'common_research_stock_pin_changed',
            'common_research_context_pin_changed', 'approved_common_research_window_closed',
            'not enough values to unpack (expected 1, got 0)', 'too many values to unpack (expected 1)'}
        if type(error) is ValueError and str(error) in known:
            receipt['guard_message'] = str(error)
    except Exception:
        receipt = dict(contract='tm-research-dispatch-first-error-v1',
            request_id=record['selection']['request_id'], run_id=record['execution']['run_id'],
            admitted_plan_sha256=scope, exception_type=type(error).__name__,
            diagnostic_detail_unavailable=True, NO_SEND=True)
    try:
        if persist:
            root = plain_path(jobs.runs / record['execution']['run_id'])
            if root.is_dir():
                receipt['observed_artifacts'] = [name for name in (
                    'PLAN.json', 'COMMON_TRANSPORT.json', 'COMMON_PROCESS_INTENT.json',
                    'COMMON_PROCESS_STDERR.txt', 'COMMON_PROCESS_EXIT.json', 'common', 'RESULT.json')
                    if os.path.lexists(root / name)]
                try:
                    durable_json(root / 'DISPATCH_FAILURE.json', receipt, exclusive=True)
                    return
                except FileExistsError:
                    # Never replace earlier evidence, including a prior torn/invalid record.
                    return
    except Exception as save_error:
        receipt['diagnostic_write_error_type'] = type(save_error).__name__
    # Missing generation directory or a failed local receipt write: preserve
    # bounded diagnostics on the existing private Consumer stderr instead.
    try:
        print(encoded(receipt).decode(), file=sys.stderr, flush=True)
    except Exception:
        pass  # A diagnostic sink failure must not change reconciliation semantics.


def _record_unverified_outcome(jobs, record, state):
    if state.get("missing") == [UNVERIFIED_OUTCOME]:
        return state
    admission = {"queue_approval": state["queue_approval"]} if state.get("queue_approval") else {}
    return jobs.state(record, "FAILED", admitted_plan_sha256=state.get("admitted_plan_sha256"),
                      missing=[UNVERIFIED_OUTCOME], **admission)


def _terminal_failure(result):
    if result["status"] != "PARTIAL":
        return [result["status"]]
    missing = result.get("missing")
    if not isinstance(missing, list):
        return ["PARTIAL"]
    return ["PARTIAL", *(reason for reason in missing[:31] if isinstance(reason, str)
                         and re.fullmatch(r"[A-Z0-9_]{1,100}", reason) and reason != "PARTIAL")]


def _reconcile_started(jobs, record, state, plan, scope, publisher):
    request = record["execution"]
    root = plain_path(jobs.runs / request["run_id"])
    try:
        if plan.get("engine_version") == COMMON_ENGINE:
            from scripts.close_unverified_pre_model import recover_operator_closure
            closed = recover_operator_closure(jobs, record, state, scope)
            if closed is not None:
                return closed
            from scripts.common_research_execution import recover_completed_common_research

            result = recover_completed_common_research(request, plan=plan, root=root)
            if result is None:
                return _record_unverified_outcome(jobs, record, state)
        else:
            result = json.loads(private_file(root / "RESULT.json"))
        if (result["plan_sha256"] != scope or result["ticker"] != request["ticker"]
                or result["NO_SEND"] is not True or not isinstance(result["status"], str)
                or result["status"] == "GENERATION_ALREADY_CLAIMED"):
            raise ValueError("recovered_research_result_scope_changed")
    except (OSError, ValueError, TypeError, KeyError):
        return _record_unverified_outcome(jobs, record, state)
    if result["status"] == "ACCEPTED_RESEARCH":
        disposition = _publish_or_fail(jobs, record, scope, publisher)
    else:
        disposition = jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=_terminal_failure(result))
    _clear_dispatch(jobs, record, scope)
    return disposition


def _waiting_for_cutoff(record, state):
    return (not record.get("execution") and bool(record.get("deferred_at"))
            and record.get("ingress_authority") == STANDING_RESEARCH
            and not record["selection"].get("analysis_as_of") and state["status"] == "QUEUED"
            and state == record.get("initial_queue_state")
            and state["queue_approval"]["authority"] == STANDING_RESEARCH)


def _advance_queued(jobs, record, state, recovering, shared_lease, executor, publisher, *,
                    lease_held=False, freeze_pending=False):
    if not recovering and _waiting_for_cutoff(record, state):
        if record["policy_sha256"] != digest(encoded(jobs.policy)):
            return jobs.state(record, "FAILED", missing=["QUEUED_RESEARCH_POLICY_CHANGED"])
        with shared_lease.acquire() as acquired:
            if not acquired:
                return None
            try:
                frozen = jobs._plan(record["selection"], personal_context=record.get("personal_context"),
                                    authenticated_ingress=True, freeze_latest=True,
                                    admitted_at=record["deferred_at"])
            except (KeyError, ValueError, OSError):
                return jobs.state(record, "FAILED", missing=["RESEARCH_PLAN_FREEZE_FAILED"])
            if frozen["public"]["missing"] == ["PROTECTED_OPERATING_WINDOW_CONFLICT"]:
                return None
            if not frozen["execution"] or frozen["public"]["research_reference"] != state["research_reference"]:
                return jobs.state(record, "FAILED", missing=frozen["public"].get("missing") or ["RESEARCH_PLAN_FREEZE_FAILED"])
            return _advance_queued(jobs, frozen, frozen["initial_queue_state"], False, shared_lease, executor,
                                   publisher, lease_held=True, freeze_pending=True)
    try:
        plan, scope = _pinned_plan(jobs, record)
        if state.get("admitted_plan_sha256") != scope:
            raise ValueError("research_job_queue_approval_changed")
        if not recovering and state["queue_approval"].get("request_sha256") != plan["request_sha256"]:
            raise ValueError("research_job_queue_approval_changed")
        standing = plan.get("model_internal_usage") == STANDING_RESEARCH
        if not recovering and standing != (record.get("ingress_authority") == STANDING_RESEARCH
                and state["queue_approval"].get("authority") == STANDING_RESEARCH):
            raise ValueError("research_job_queue_approval_changed")
    except (ValueError, KeyError):
        if recovering:
            return _record_unverified_outcome(jobs, record, state)
        return jobs.state(record, "FAILED", missing=["QUEUED_RESEARCH_APPROVAL_CHANGED"])

    request = record["execution"]
    root = plain_path(jobs.runs / request["run_id"])
    recovering = recovering or root.exists()
    if not recovering:
        if blocker := execution_blocker(plan):
            return jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=[blocker.upper()])
        canonical = plan.get("engine_version") == COMMON_ENGINE
        now = datetime.now(timezone.utc)
        cutoff = _cutoff(request["analysis_as_of"])
        late = _cutoff(request["execution_window"]["ends_at"]) if canonical or request.get("citation_recovery") else cutoff
        if standing:
            late = cutoff
        if now >= late:
            if freeze_pending:
                # Local preparation can cross the tentative cutoff (for
                # example after a suspended host resumes). No plan or dispatch
                # was persisted, so the latest request still owns a future gap.
                return None
            return jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=["EXECUTION_WINDOW_EXPIRED"])
        if canonical and now < _common_dispatch_start(plan):
            return None

    with (nullcontext(True) if lease_held else shared_lease.acquire()) as acquired:
        if not acquired:
            return _WAIT_TO_RECONCILE if recovering else None
        if recovering:
            return _reconcile_started(jobs, record, state, plan, scope, publisher)
        try:
            _protect_schedules(jobs, request)
            if standing and _cutoff(request["execution_window"]["ends_at"]) > standing_deadline(
                    jobs.policy, starts=datetime.now(timezone.utc), cutoff=_cutoff(request["analysis_as_of"]),
                    market=request["market"], maximum_model_attempts=plan["maximum_model_attempts"],
                    **execution_fields(plan)):
                return None
        except ValueError:
            return None

        def mark_running(approved):
            # Release verification and shared provider-lane checks can take time.
            # Recheck immediately before durable RUNNING/dispatch, still under
            # the same shared lease. A latest request is not frozen by a defer.
            _protect_schedules(jobs, request)
            if standing and datetime.now(timezone.utc) >= cutoff:
                raise ResearchPriorityDeferred("research_cutoff_passed_during_preflight")
            if freeze_pending:
                durable_json(jobs.requests / (record["selection"]["request_id"] + ".json"), record)
            jobs.state(record, "RUNNING", admitted_plan_sha256=approved, queue_approval=state["queue_approval"])
            durable_json(jobs.root / DISPATCH_RECEIPT, _dispatch_receipt(record, approved), exclusive=True)

        selected_executor = partial(executor, recovery_jobs=jobs) if request.get("citation_recovery") else executor
        try:
            result = dispatch_approved_plan(request, output=jobs.runs, plan=plan, approval=scope,
                                            on_dispatch=mark_running, executor=selected_executor)
        except Exception as dispatch_error:
            try:
                current_state = jobs.read_state(record)
            except _QUEUE_READ_ERRORS as error:
                _record_dispatch_failure(jobs, record, scope, dispatch_error, persist=False)
                raise ResearchReconciliationRequired(record["selection"]["request_id"]) from error
            if current_state["status"] == "RUNNING":
                _record_dispatch_failure(jobs, record, scope, dispatch_error)
                return _reconcile_started(jobs, record, current_state, plan, scope, publisher)
            if (isinstance(dispatch_error, ResearchPriorityDeferred)
                    or freeze_pending and isinstance(dispatch_error, ValueError)
                    and str(dispatch_error) == "approved_common_research_window_closed"):
                return None
            blocker = ("EXISTING_SHARED_KIWOOM_LANE_REQUIRED" if str(dispatch_error) == "existing_shared_kiwoom_lane_required"
                       else "RESEARCH_DISPATCH_REJECTED")
            return jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=[blocker])
        if result["status"] == "ACCEPTED_RESEARCH":
            disposition = _publish_or_fail(jobs, record, scope, publisher)
        elif result["status"] == "GENERATION_ALREADY_CLAIMED":
            return _reconcile_started(jobs, record, jobs.read_state(record), plan, scope, publisher)
        else:
            disposition = jobs.state(record, "FAILED", admitted_plan_sha256=scope, missing=_terminal_failure(result))
        _clear_dispatch(jobs, record, scope)
        return disposition


def drain_queue_once(jobs, *, shared_lease, executor=None, publisher=publish_result, monitoring_database=None, monitoring_data_dir=None):
    """Claim at most one approved request under the existing worker lock."""
    try:
        with _worker_lock(jobs):
            queued = _queued_jobs(jobs)
            # Reconcile an existing dispatch first. Management is a short local
            # transaction serialized by the very same worker and shared lease.
            if monitoring_database is not None and not _active_dispatch(jobs) and not any(not r[0] for r in queued):
                from app.services.monitoring_management import pending_changes, run_change
                changes = pending_changes(jobs)
                if changes:
                    with shared_lease.acquire() as acquired:
                        if acquired:
                            _, _, _, record, state = changes[0]
                            return run_change(jobs, record, state, database=monitoring_database,
                                              data_dir=monitoring_data_dir)
            for unstarted, _, _, record, state in queued:
                result = _advance_queued(jobs, record, state, not unstarted, shared_lease, executor or execute,
                                         publisher)
                if result is _WAIT_TO_RECONCILE:
                    return None
                if result is not None:
                    return result
    except ResearchReconciliationRequired as error:
        return dict(status="FAILED", missing=[RECONCILIATION_REQUIRED], request_id=error.request_id, NO_SEND=True)
    except ResearchWorkerBusy:
        pass
    return None


def serve(jobs, *, shared_lease, monitoring_database=None, monitoring_data_dir=None):
    """Stay available without a job-specific terminal or server."""
    stopped = Event()
    previous = {number: signal.signal(number, lambda *_: stopped.set()) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        reported = None
        while not stopped.is_set():
            result = drain_queue_once(jobs, shared_lease=shared_lease, monitoring_database=monitoring_database, monitoring_data_dir=monitoring_data_dir)
            issue = result if result and result.get("missing") in ([RECONCILIATION_REQUIRED], [UNVERIFIED_OUTCOME]) else None
            if issue is not None and issue != reported:
                print(encoded(dict(request_id=issue["request_id"], missing=issue["missing"], NO_SEND=True)).decode(),
                      file=sys.stderr, flush=True)
            reported = issue
            stopped.wait(1)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def run_one(jobs, request_id, *, publisher=publish_result):
    with _worker_lock(jobs):
        record = jobs.request_record(request_id)
        if "monitoring_registration" in record:
            raise ValueError("monitoring_registration_requires_authorized_session")
        state = jobs.read_state(record)
        request = record["execution"]
        if not request or state["status"] == "READY":
            return jobs.status(record["selection"])
        if state["status"] == "APPROVAL_REQUIRED":
            if any(not row[0] for row in _queued_jobs(jobs)):
                raise ResearchReconciliationRequired()
            return _approve_for_queue(jobs, record)
        if state.get("missing") == ["CATALOG_PUBLICATION_FAILED"]:
            _, scope = _pinned_plan(jobs, record)
            if state.get("admitted_plan_sha256") == scope:
                return _publish_or_fail(jobs, record, scope, publisher)
        return jobs.status(record["selection"])



def run_registration(jobs, request_id, *, session_scope):
    """Use the existing local TTY approval and a caller-authorized Session."""
    from sqlmodel import select

    from app.models.security import SecurityMaster
    from app.models.watchlist import WatchlistItem
    from app.schemas.thesis import MonitoringItemCreate
    from app.services.canonical_research_publication import CONTRACT as CANONICAL_RESEARCH_CONTRACT
    from app.services.monitoring_registration_preview import (
        REGISTRATION_WRITE_STARTED, _registration_response, registration_plan,
    )
    from app.services.monitoring_service import get_monitoring_item, register_monitoring_item
    from app.services.official_security_identity_service import (
        OfficialSecurityIdentityEvidence, OfficialSecurityIdentityService, load_official_identity_provenance,
    )
    from app.services.security_identity_service import (
        IDENTITY_CONFLICT, TIER_A_AUTHORITATIVE, identity_source_tier, resolve_security_identity,
    )

    with _worker_lock(jobs):
        record = jobs.request_record(request_id)
        plan = record.get("monitoring_registration")
        selection = record["selection"]
        if not plan or selection.get("request_id") != request_id or selection.get("action") != "REGISTER":
            raise ValueError("exact_register_request_required")
        state = jobs.read_state(record)
        if state["status"] in {"REGISTERED_PENDING_ONBOARDING", "ALREADY_ACTIVE", "ALREADY_REGISTERED"}:
            return _registration_response(selection, state["status"])
        verify_prior_write = state["status"] == REGISTRATION_WRITE_STARTED
        if not verify_prior_write and state["status"] != "APPROVAL_REQUIRED":
            return _registration_response(selection, "BLOCKED", ["UNRECOGNIZED_REGISTRATION_STATE"])
        catalog, _ = jobs.catalog_snapshot(strict=True)
        public, current_plan = registration_plan(catalog, selection)
        if current_plan != plan:
            return (_registration_response(selection, "REQUEST_CONFLICT", ["BOUND_RESEARCH_CHANGED"])
                    if current_plan else public)

        operation = "VERIFY_PRIOR_WRITE_ONLY" if verify_prior_write else "REGISTER_PENDING_ONLY"
        confirm_operator_scope(digest(encoded(plan)), dict(plan, operation=operation))
        catalog, _ = jobs.catalog_snapshot(strict=True)
        public, current_plan = registration_plan(catalog, selection)
        if current_plan != plan:
            return (_registration_response(selection, "REQUEST_CONFLICT", ["BOUND_RESEARCH_CHANGED"])
                    if current_plan else public)

        ticker, exchange = selection["ticker"], selection["exchange"]
        expected = plan["archived_identity"]
        with session_scope() as session:
            duplicate = session.exec(select(WatchlistItem).where(WatchlistItem.ticker == ticker)).first()
            if duplicate:
                if duplicate.exchange != exchange:
                    return _registration_response(selection, "BLOCKED", ["WATCHLIST_LISTING_CONFLICT"])
                status = "ALREADY_ACTIVE" if duplicate.monitoring_member else "ALREADY_REGISTERED"
                jobs.state(record, status)
                return _registration_response(selection, status)
            if verify_prior_write:
                return _registration_response(selection, "BLOCKED", ["PRIOR_WRITE_OUTCOME_REQUIRES_REVIEW"])

            security = session.exec(select(SecurityMaster).where(SecurityMaster.ticker == ticker)).first()
            if (security is None or not security.canonical_security_id or not security.company_name.strip()
                    or identity_source_tier(security.identity_provider, security.identity_quality) != TIER_A_AUTHORITATIVE
                    or security.identity_quality not in {"verified", "full"}):
                return _registration_response(selection, "BLOCKED", ["AUTHORITATIVE_SECURITY_MASTER_REQUIRED"])
            if (security.ticker != ticker or security.exchange != exchange or security.country != expected["country"]
                    or expected.get("source_basis") == CANONICAL_RESEARCH_CONTRACT
                    and security.canonical_security_id != expected["canonical_security_id"]
                    or resolve_security_identity(company_name=security.company_name, security_master=security)
                    ["identity_state"] == IDENTITY_CONFLICT):
                return _registration_response(selection, "BLOCKED", ["OPERATING_IDENTITY_MISMATCH"])
            if expected["country"] == "KR":
                issuer_matches = security.corp_code == expected["corp_code"]
            else:
                evidence = load_official_identity_provenance(session, ticker)
                issuer_matches = (
                    bool(evidence) and str(security.cik or "").zfill(10) == expected["cik"]
                    and OfficialSecurityIdentityService().plan(
                        security, OfficialSecurityIdentityEvidence.from_payload(evidence)
                    )["action"] == "no_op_already_authoritative"
                )
            if not issuer_matches:
                return _registration_response(selection, "BLOCKED", ["OPERATING_ISSUER_OR_OFFICIAL_EVIDENCE_MISMATCH"])

            payload = MonitoringItemCreate(ticker=ticker, exchange=exchange, company_name=security.company_name,
                core_thesis=selection["monitoring_thesis"], validation_metrics=selection["triggers"])
            # The Writer owns its commit. If any later step fails, this existing
            # job state permits only an authorized duplicate/readback check.
            jobs.state(record, REGISTRATION_WRITE_STARTED)
            register_monitoring_item(session, payload, registration_security=security)
            readback = get_monitoring_item(session, ticker)
            if (readback is None or readback.ticker != ticker or readback.exchange != exchange or readback.active
                    or readback.production_eligible or not readback.monitoring_requested
                    or readback.onboarding_state != "PENDING_ONBOARDING" or readback.thesis is None
                    or readback.thesis.core_thesis != payload.core_thesis
                    or readback.thesis.validation_metrics != payload.validation_metrics):
                raise ValueError("monitoring_registration_writer_readback_mismatch")
        registration = _registration_response(selection, "REGISTERED_PENDING_ONBOARDING")
        jobs.state(record, registration["status"])
        registration["executed"] = True
        return registration


@contextmanager
def _operating_registration_session():
    """Open the existing owner's configured session only after local approval."""
    from sqlalchemy.engine import make_url

    from app.config import get_settings

    url = make_url(get_settings().database_url)
    # The existing SQLite engine may create a database when its target is absent.
    if url.get_backend_name() == "sqlite" and (not url.database or not Path(url.database).is_file()):
        raise ValueError("existing_operating_registration_database_required")

    from app.database import get_session

    with contextmanager(get_session)() as session:
        yield session


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-root",type=Path,required=True)
    parser.add_argument("--policy",type=Path,required=True)
    parser.add_argument("--policy-sha256",required=True)
    parser.add_argument("--base-catalog",type=Path,required=True)
    parser.add_argument("--base-catalog-sha256",required=True)
    parser.add_argument("--request-id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recover-from", help="Prepare a new offline child from this failed request ID")
    mode.add_argument("--register", action="store_true",
                      help="Confirm and execute one saved REGISTER using the existing local operating session")
    mode.add_argument("--approve-queued", action="store_true",
                      help="Confirm local approval and queue one existing research request")
    mode.add_argument("--serve", action="store_true", help="Consume locally approved research requests")
    parser.add_argument("--monitoring-database", type=Path,
                        help="The exact existing operating database already exposed by MCP inventory")
    parser.add_argument("--monitoring-data-dir", type=Path,
                        help="Existing operating data directory for the legacy thesis export")
    parser.add_argument("--shared-lease", type=Path,
                        help="Existing shared lease used by the regular and preopen jobs")
    parser.add_argument("--recovery-start",help="Start of the new approval window, with timezone")
    parser.add_argument("--recovery-end",help="End of the new approval window, with timezone")
    args=parser.parse_args()
    if args.monitoring_database is not None or args.monitoring_data_dir is not None:
        if (not args.serve or args.monitoring_database is None or args.monitoring_data_dir is None
                or not args.monitoring_database.is_absolute() or not args.monitoring_data_dir.is_absolute()
                or not args.monitoring_database.is_file() or not args.monitoring_data_dir.is_dir()):
            parser.error("monitoring database and data directory must be existing absolute operating paths in --serve")
    if args.serve:
        if args.request_id or not args.shared_lease or not args.shared_lease.is_absolute():
            parser.error("--serve requires an absolute --shared-lease and no --request-id")
    elif not args.request_id or args.shared_lease:
        parser.error("a --request-id is required outside --serve; --shared-lease is for --serve")
    if bool(args.recover_from) != bool(args.recovery_start and args.recovery_end):
        parser.error("--recover-from requires both recovery window arguments")
    if not args.recover_from and (args.recovery_start or args.recovery_end):
        parser.error("recovery window arguments require --recover-from")
    policy=read_pinned({"path":str(args.policy),"sha256":args.policy_sha256})
    jobs=ResearchJobs(args.job_root,base_catalog={"path":str(args.base_catalog),"sha256":args.base_catalog_sha256},policy=policy)
    if args.serve:
        serve(jobs, shared_lease=SharedResearchLease(args.shared_lease), monitoring_database=args.monitoring_database, monitoring_data_dir=args.monitoring_data_dir)
        return
    if args.recover_from:
        result = prepare_child(jobs,args.recover_from,args.request_id,args.recovery_start,args.recovery_end)
    elif args.register:
        result = run_registration(jobs, args.request_id, session_scope=_operating_registration_session)
    elif args.approve_queued:
        result = approve_for_queue(jobs, args.request_id)
    else:
        result = run_one(jobs,args.request_id)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
