"""Host-local, operator-approved entry to the existing bounded research runner."""
import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path
import sys

from app.services.common_research_policy import COMMON_ENGINE
from app.services.dated_research_model import digest, encoded
from app.services.on_demand_research import _observed_sources, prepare_research_request
from app.services.research_artifact_budget import plain_path
from scripts.on_demand_research_execution import _preserved, _require_open_window, compile_plan, execute

MODEL_COST_CONFIRMATION = "ACCEPT_UNOBSERVABLE_CLI_ATTEMPTS_AND_CREDITS"
_SHARED_LEASE_FD = ContextVar("research_shared_schedule_lease_fd", default=None)
_APPROVED_DISPATCH = ContextVar("local_research_approved_dispatch", default=None)


@contextmanager
def owned_research_shared_lease(file):
    token = _SHARED_LEASE_FD.set(file)
    try:
        yield
    finally:
        _SHARED_LEASE_FD.reset(token)


def research_shared_lease_fds():
    file = _SHARED_LEASE_FD.get()
    return () if file is None else (file,)


def research_dispatch_is_bound(approval, output):
    return bool(research_shared_lease_fds()) and _APPROVED_DISPATCH.get() == (
        approval, str(plain_path(Path(output).absolute())))


def requires_kiwoom_sequence(provider_caps):
    return bool({"Kiwoom", "kiwoom", "ohlcv_analyst"}.intersection(provider_caps))


def preview(request, *, output):
    if "citation_recovery" in request:
        plan = compile_plan(request,output=output)
        return dict(status="APPROVAL_REQUIRED",plan=plan,plan_sha256=digest(encoded(plan)),
                    approved_provider_caps={},run_reference=plan["run_id"],financial_http=0,model_invocations=0,NO_SEND=True)
    response = execute(request, output=output)
    if response["status"] == "READBACK":
        return response
    plan = response["plan"]
    if plan.get("engine_version") == COMMON_ENGINE:
        response.update(approved_provider_caps=plan["maximum_provider_physical_http"],
                        run_reference=plan["run_id"])
        if blocker := execution_blocker(plan):
            response["execution_blocker"] = blocker
        return response
    if response["status"] == "MODEL_NOT_RUN":
        response["status"] = "APPROVAL_REQUIRED"
    subject = {key: request[key] for key in ("ticker", "market", "exchange", "analysis_as_of")}
    prepared = prepare_research_request(**subject, company_archive=request.get("company_archive"),
        stock_receipt=request.get("stock_receipt"), stock_receipt_dir=request.get("stock_receipt_dir"))
    sources = prepared["sources"]
    if request.get("original_financial"):
        view, _ = _preserved(request)
        stock = sources["stock"]
        sources = _observed_sources(view, stock["reference"], stock["original_receipt"], "PRESERVED_REFERENCE")
    response["source_status"] = {name: item["status"] for name, item in sources.items()}
    response["source_status"]["identity"] = (response["plan"]["official_identity"] or {}).get(
        "status", "AVAILABLE" if request.get("official_identity") else "IDENTITY_PENDING")
    response["approved_provider_caps"] = response["plan"]["maximum_provider_physical_http"]
    response["run_reference"] = response["plan"]["run_id"]
    if plan_blocker := execution_blocker(response["plan"]):
        response["execution_blocker"] = plan_blocker
    return response


def execution_blocker(plan):
    if plan.get("engine_version") != COMMON_ENGINE and not plan.get("citation_recovery"):
        return "canonical_research_plan_required"
    if plan["stock_mcp_latest"]:
        return "approved_stock_handoff_must_be_completed_separately"
    if plan["approval_requires_official_identity"]:
        return "approved_official_identity_required_before_execution"
    return None


def confirm_operator_scope(approval, details, *, qualification=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("host_operator_terminal_required")
    print(encoded(details).decode(), flush=True)
    expected = f"APPROVE {approval}"
    if qualification:
        expected += " " + qualification
    if input(f"Run this exact scope only if you approve. Enter {expected}\n") != expected:
        raise ValueError("exact_operator_plan_approval_required")


def confirm_research_plan(request, *, output, plan):
    """Apply the original exact local approval to the already compiled request."""
    if blocker := execution_blocker(plan):
        raise ValueError(blocker)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("host_operator_terminal_required")
    _require_open_window(plan)
    approval = digest(encoded(plan))
    details = preview(request, output=output)
    if details.get("plan_sha256") != approval:
        raise ValueError("research_job_plan_pin_changed")
    confirm_operator_scope(approval, details, qualification=MODEL_COST_CONFIRMATION)
    _require_open_window(plan)
    return approval


def dispatch_approved_plan(request, *, output, plan, approval, on_dispatch, executor=execute):
    """Recheck the existing dispatch boundary after trusted local approval."""
    if not research_shared_lease_fds():
        raise ValueError("existing_shared_schedule_lease_required")
    if (plan['request_sha256'] != digest(encoded(request)) or digest(encoded(plan)) != approval
            or plan['output_root'] != str(plain_path(Path(output).absolute()))):
        raise ValueError("research_job_plan_pin_changed")
    if blocker := execution_blocker(plan):
        raise ValueError(blocker)
    _require_open_window(plan, dispatch=True)
    if plan.get("engine_version") == COMMON_ENGINE and executor is execute:
        from scripts.common_research_execution import _verify_release

        _verify_release(request["common_research"])
    sequence = None
    if requires_kiwoom_sequence(plan["maximum_provider_physical_http"]):
        from app.services.kiwoom_global_lane import configured_lane

        lane = configured_lane()
        if lane is None:
            raise ValueError("existing_shared_kiwoom_lane_required")
        sequence = lane._state()["sequence"]
    plain_path(Path(plan["output_root"])).mkdir(mode=0o700, parents=True, exist_ok=True)
    on_dispatch(approval)
    token = _APPROVED_DISPATCH.set((approval, plan["output_root"]))
    try:
        return executor(request, output=output, approved_plan_sha=approval, accept_internal_cost=True,
                        lane_start_sequence=sequence)
    finally:
        _APPROVED_DISPATCH.reset(token)


def approved_run(request, *, output):
    if request.get("research_reference"):
        return execute(request, output=output)
    raise ValueError("local_research_worker_queue_required")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preview", "approved-run"))
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(plain_path(args.request).read_bytes())
    entry = preview if args.mode == "preview" else approved_run
    print(encoded(entry(request, output=args.output)).decode())


if __name__ == "__main__":
    main()
