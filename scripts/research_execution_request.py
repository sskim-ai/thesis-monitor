"""Host-local, operator-approved entry to the existing bounded research runner."""
import argparse
import json
from pathlib import Path
import sys

from app.services.dated_research_model import digest, encoded
from app.services.on_demand_research import _observed_sources, prepare_research_request
from app.services.research_artifact_budget import plain_path
from scripts.on_demand_research_execution import _preserved, _require_open_window, compile_plan, execute

MODEL_COST_CONFIRMATION = "ACCEPT_UNOBSERVABLE_CLI_ATTEMPTS_AND_CREDITS"


def preview(request, *, output):
    if "citation_recovery" in request:
        plan = compile_plan(request,output=output)
        return dict(status="APPROVAL_REQUIRED",plan=plan,plan_sha256=digest(encoded(plan)),
                    approved_provider_caps={},run_reference=plan["run_id"],financial_http=0,model_invocations=0,NO_SEND=True)
    response = execute(request, output=output)
    if response["status"] == "READBACK":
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
    if plan["stock_mcp_latest"]:
        return "approved_stock_handoff_must_be_completed_separately"
    if plan["approval_requires_official_identity"]:
        return "approved_official_identity_required_before_execution"
    if plan["market"] == "us" and "financials" in plan["live_sources"]:
        return "existing_offline_capture_archive_does_not_support_sec_financials"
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


def approved_run(request, *, output, on_approved=None, executor=execute):
    plan = compile_plan(request, output=output)
    if request.get("research_reference"):
        return execute(request, output=output)
    if blocker := execution_blocker(plan):
        raise ValueError(blocker)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("host_operator_terminal_required")
    _require_open_window(plan)
    approval = digest(encoded(plan))
    confirm_operator_scope(approval, preview(request, output=output), qualification=MODEL_COST_CONFIRMATION)
    _require_open_window(plan)
    sequence = None
    if "Kiwoom" in plan["maximum_provider_physical_http"]:
        from app.services.kiwoom_global_lane import configured_lane

        lane = configured_lane()
        if lane is None:
            raise ValueError("existing_shared_kiwoom_lane_required")
        sequence = lane._state()["sequence"]
    plain_path(Path(plan["output_root"])).mkdir(mode=0o700, parents=True, exist_ok=True)
    if on_approved:
        on_approved(approval)
    print(encoded(dict(status="APPROVED_RUN_REQUESTED", run_reference=plan["run_id"],
                       output_root=plan["output_root"], NO_SEND=True)).decode(), flush=True)
    return executor(request, output=output, approved_plan_sha=approval, accept_internal_cost=True,
                    lane_start_sequence=sequence)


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
