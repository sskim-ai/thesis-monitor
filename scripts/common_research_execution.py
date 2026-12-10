"""Dispatch an approved research job to the pinned common-engine checkout."""
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess

from app.services.common_research_policy import (COMMON_ENGINE, STANDING_RESEARCH, valid_provider_scope,
    execution_fields, common_profile)
from app.services.dated_research_model import digest, encoded
from app.services.research_artifact_budget import plain_path
from app.services.research_holder_context import bound_common_holder_context
from app.services.research_jobs import private_file
from app.services.research_stock_transport_limits import (
    STANDARD_DOCUMENT_BYTES, STOCK_RECEIPT_BYTES, COMMON_TRANSPORT_BYTES,
    decode_common_transport, validate_common_transport_size,
)
from app.services.unified_run_artifacts import durable_bytes, durable_json


REQUEST_CONTRACT = "tm-exact-research-request-v1"
RESULT_CONTRACT = "tm-exact-research-result-v1"


def _pinned_file(pin, *, interpreter=False):
    path = Path(pin["path"])
    path = plain_path(path.parent) / path.name if interpreter else plain_path(path)
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != pin["sha256"]:
            raise ValueError("common_research_file_pin_changed")
    return path


def _verify_release(config):
    checkout = plain_path(config["root"])
    entry = _pinned_file(config["entry"])
    if entry != checkout / "app/jobs/exact_research.py":
        raise ValueError("common_research_runtime_entry_changed")
    python = _pinned_file(config["python"], interpreter=True)
    policy = _pinned_file(config["engine_policy"])
    commit, tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "HEAD^{tree}"], cwd=checkout, text=True,
    ).splitlines()
    changed = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", "app", "scripts"], cwd=checkout,
    )
    if (commit, tree) != (config["commit"], config["tree"]) or changed:
        raise ValueError("common_research_release_changed")
    return checkout, python, policy


def cold_integrated_readback(accepted, common_directory, engine_config):
    """Invoke the pinned engine's existing pure reader; no execution authority."""
    if engine_config is None:
        raise ValueError('canonical_research_integrated_reader_pin_required')
    checkout, python, _ = _verify_release(engine_config)
    root = plain_path(Path(common_directory))
    # The reader is part of the already pinned checkout. Keep the input as JSON
    # data and leave model dispatch, Source creation and locks out of this path.
    code = (
        "import json,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
        "from app.services.model_execution_plan import ModelExecutionPlan; "
        "from app.services.model_timeout_retry import read_no_send_partition; "
        "r=Path(sys.argv[2]); a=json.loads((r/'RESULT.json').read_bytes()); "
        "p=ModelExecutionPlan.from_dict(json.loads((r/'model-plan.json').read_bytes())['model_plan']); "
        "j=Path(json.loads((r/'model-runtime-preflight.json').read_bytes())['invocation_journal']); "
        "c=r/'unified-snapshot-runs'/a['terminal']['child_binding']['run_id']; "
        "v=read_no_send_partition(c,plan=p,invocation_journal=j,archived=True); "
        "v.update(plan_sha256=p.sha256,execution_profile=p.execution_profile); print(json.dumps(v,sort_keys=True))"
    )
    completed = subprocess.run([str(python), '-I', '-B', '-c', code, str(checkout), str(root)],
        cwd=checkout, check=True, capture_output=True, timeout=120)
    if len(completed.stdout) > 32 * 1024:
        raise ValueError('canonical_research_integrated_readback_oversized')
    report = json.loads(completed.stdout)
    terminal = accepted['terminal']
    if (report.get('status') != terminal['status'] or report.get('unissued')
            or report.get('analysis_topology') != 'INTEGRATED_ANALYSIS_V1'
            or report.get('execution_profile') != accepted['request_scope'].get('execution_profile')
            or report.get('actual_model_stages') != ['MARKET','BUSINESS_CORE','INVESTMENT_DECISION']
            or report.get('plan_sha256') != accepted['model_plan_sha256']
            or report.get('physical_attempts') != accepted['accounting']['model_invocations']
            or report.get('count') != len(accepted['rendered']['messages'])
            or report.get('separate_b2_model_calls') != 0
            or report.get('message_sha256') != {row['message_id']: digest(encoded(row))
                                               for row in accepted['rendered']['messages']}):
        raise ValueError('canonical_research_integrated_readback_changed')
    return report


def common_transport(request, plan, plan_sha, lane_sequence):
    from scripts.on_demand_research_execution import _stock
    from scripts.research_execution_request import requires_kiwoom_sequence

    providers = plan["maximum_provider_physical_http"]
    needs_lane = requires_kiwoom_sequence(providers)
    valid_lane = type(lane_sequence) is int and lane_sequence >= 0 if needs_lane else lane_sequence is None
    if not valid_lane:
        raise ValueError("common_research_lane_sequence_required")
    stock = _stock(request)
    stock_sha = digest(encoded(stock)) if stock is not None else None
    if stock_sha != plan["stock_receipt_sha256"]:
        raise ValueError("common_research_stock_pin_changed")
    holder = bound_common_holder_context(request, stock)
    if (holder["sha256"] if holder else None) != plan["research_context_sha256"]:
        raise ValueError("common_research_context_pin_changed")
    scope = {key: request[key] for key in ("request_id", "run_id", "ticker", "market", "exchange", "analysis_as_of")}
    maximum = None if plan["model_internal_usage"] == STANDING_RESEARCH else sum(providers.values())
    if not valid_provider_scope(providers, maximum):
        raise ValueError("common_research_provider_policy_required")
    scope.update(execution_window=plan["execution_window"], provider_caps=providers, max_http=maximum,
                 **execution_fields(plan),
                 stock_receipt_sha256=stock_sha, context_sha256=plan["research_context_sha256"],
                 identity_discovery=plan["identity_discovery"], max_model_attempts=plan["maximum_model_attempts"],
                 kiwoom_lane_start_sequence=lane_sequence)
    configured = common_profile(request['common_research'], request['market'])
    if execution_fields(plan) != execution_fields(configured):
        raise ValueError('common_research_execution_policy_changed')
    return validate_common_transport_size(dict(contract=REQUEST_CONTRACT, request_scope=scope, approval_plan_sha256=plan_sha,
                request_sha256=plan["request_sha256"],
                configuration_sha256=digest(encoded(request["common_research"])),
                holder_context=holder, stock_reference=stock))


def _run_common(config, transport, root, *, lease_fd):
    validate_common_transport_size(transport)
    checkout, python, policy = _verify_release(config)
    release_policy = config["engine_policy"]["sha256"]
    command = [str(python), "-I", "-B", "-c",
        "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('app.jobs.exact_research',run_name='__main__')",
        str(checkout), "--output", str(root), "--lease-fd", str(lease_fd), "--policy", str(policy),
        "--policy-sha256", release_policy]
    from scripts.research_process_capture import capture_process

    parent = plain_path(root.parent)
    intent = dict(contract='tm-common-process-intent-v1', transport_sha256=digest(encoded(transport)),
                  started_at=datetime.now(timezone.utc).isoformat(), NO_SEND=True)
    durable_json(parent / 'COMMON_PROCESS_INTENT.json', intent, exclusive=True)
    stderr, observed = capture_process(command, input_bytes=encoded(transport), cwd=checkout,
                                       pass_fds=(lease_fd,))
    durable_bytes(parent / 'COMMON_PROCESS_STDERR.txt', stderr, exclusive=True)
    durable_json(parent / 'COMMON_PROCESS_EXIT.json', dict(observed,
        contract='tm-common-process-exit-v1', intent_sha256=digest(encoded(intent)),
        stderr_retained_sha256=digest(stderr), stderr_retained_bytes=len(stderr), NO_SEND=True), exclusive=True)
    if observed['returncode'] != 0:
        raise ValueError('common_research_child_failed')


def _verify_process_completion(root, transport):
    intent_path = root / 'COMMON_PROCESS_INTENT.json'
    if not intent_path.exists():
        # Previously completed releases did not record process receipts. Their
        # original accepted-result verification remains unchanged.
        return
    intent = json.loads(private_file(intent_path))
    observed = json.loads(private_file(root / 'COMMON_PROCESS_EXIT.json'))
    if (intent.get('contract') != 'tm-common-process-intent-v1' or intent.get('NO_SEND') is not True
            or intent.get('transport_sha256') != digest(encoded(transport))
            or observed.get('contract') != 'tm-common-process-exit-v1' or observed.get('NO_SEND') is not True
            or observed.get('intent_sha256') != digest(encoded(intent))
            or type(observed.get('returncode')) is not int or observed['returncode'] != 0):
        raise ValueError('common_research_process_exit_unverified')
    stderr_path = plain_path(root / 'COMMON_PROCESS_STDERR.txt')
    with stderr_path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        import stat
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size != observed.get('stderr_retained_bytes')
                or not 0 <= info.st_size <= 60 * 1024
                or file_digest(stream, 'sha256').hexdigest() != observed.get('stderr_retained_sha256')):
            raise ValueError('common_research_process_stderr_changed')


def _pin(path, raw, *, max_bytes=STANDARD_DOCUMENT_BYTES):
    if (type(max_bytes) is not int or max_bytes not in (STANDARD_DOCUMENT_BYTES, STOCK_RECEIPT_BYTES)
            or len(raw) > max_bytes):
        raise ValueError("common_research_publication_artifact_too_large")
    try:
        durable_bytes(path, raw, exclusive=True)
    except FileExistsError:
        if private_file(path, max_bytes=max_bytes) != raw:
            raise ValueError("common_research_publication_artifact_changed")
    return dict(path=str(path), sha256=digest(raw))


def _materialize_result(request, plan, root, transport):
    _verify_process_completion(root, transport)
    raw = private_file(root / "common" / "RESULT.json")
    accepted = json.loads(raw)
    scope = transport["request_scope"]
    echoed = ("request_scope", "approval_plan_sha256", "request_sha256", "configuration_sha256")
    if (accepted.get("contract") != RESULT_CONTRACT or accepted.get("NO_SEND") is not True
            or any(accepted.get(key) != transport[key] for key in echoed)):
        raise ValueError("common_research_terminal_binding_changed")
    status = accepted["status"]
    if status not in {"ACCEPTED_RESEARCH", "PARTIAL"}:
        raise ValueError("common_research_terminal_not_closed")
    accounting = accepted["accounting"]
    counts = accounting["providers"]
    financial_http, models = accounting["financial_http"], accounting["model_invocations"]
    if (type(financial_http) is not int or type(models) is not int or not isinstance(counts, dict)
            or any(type(value) is not int or value < 0 or provider not in scope["provider_caps"]
                   or scope["max_http"] is not None and value > scope["provider_caps"][provider]
                   for provider, value in counts.items())
            or financial_http != sum(counts.values())
            or scope["max_http"] is not None and financial_http > scope["max_http"]
            or not 0 <= models <= scope["max_model_attempts"]):
        raise ValueError("common_research_accepted_accounting_changed")
    result = dict(ticker=request["ticker"], status=status, engine_version=COMMON_ENGINE,
                  plan_sha256=transport["approval_plan_sha256"], plan=plan, NO_SEND=True,
                  financial_http=financial_http, model_invocations=models,
                  common_terminal_sha256=digest(raw), monitoring_registration="NOT_EXECUTED")
    if status == "PARTIAL":
        missing = accepted.get("missing") or ["COMMON_RESEARCH_INCOMPLETE"]
        if not isinstance(missing, list) or len(missing) > 24 or any(
            not isinstance(reason, str) or not re.fullmatch(r"[A-Z0-9_]{1,100}", reason) for reason in missing
        ):
            raise ValueError("common_research_partial_reasons_rejected")
        result["missing"] = missing
    else:
        from app.services.canonical_research_publication import validate_stage_artifacts
        from app.services.stock_chart_saved_research import load_saved_research

        if models < len(plan["model_stages"]):
            raise ValueError("common_research_accepted_accounting_changed")
        validate_stage_artifacts(accepted, root / "common", require_holder_adjudication=True,
                                 engine_config=request['common_research'])
        source = dict(contract=COMMON_ENGINE, request_scope=scope, approved_plan_sha256=transport["approval_plan_sha256"],
                      request_sha256=transport["request_sha256"], configuration_sha256=transport["configuration_sha256"],
                      stock_receipt_sha256=scope["stock_receipt_sha256"], research_context=request.get("research_personal_context"),
                      holder_context=transport["holder_context"], accepted_sha256=digest(raw))
        stock = transport["stock_reference"]
        entry = dict(input=_pin(root / "CANONICAL_INPUT.json", encoded(source)),
                     accepted=_pin(root / "CANONICAL_ACCEPTED.json", raw),
                     stock=_pin(root / request["stock_receipt"], encoded(stock),
                                max_bytes=STOCK_RECEIPT_BYTES) if stock is not None else None)
        load_saved_research(entry, request["ticker"])
        result["catalog"] = _pin(root / "CATALOG.json", encoded({"research": {request["ticker"]: {request["run_id"]: entry}}}))
    _pin(root / "RESULT.json", encoded(result))
    return result


def recover_completed_common_research(request, *, plan, root):
    if not (root / "common" / "RESULT.json").is_file():
        return None
    transport = decode_common_transport(private_file(
        root / "COMMON_TRANSPORT.json", max_bytes=COMMON_TRANSPORT_BYTES))
    observed_sequence = transport["request_scope"]["kiwoom_lane_start_sequence"]
    if transport != common_transport(request, plan, digest(encoded(plan)), observed_sequence):
        raise ValueError("common_research_transport_changed")
    return _materialize_result(request, plan, root, transport)


def execute_common_research(request, *, plan, result, output, approved_plan_sha, lane_start_sequence):
    if approved_plan_sha is None:
        return dict(result, status="APPROVAL_REQUIRED", approved_provider_caps=plan["maximum_provider_physical_http"],
                    run_reference=plan["run_id"])
    from scripts.on_demand_research_execution import _require_open_window
    from scripts.research_execution_request import research_dispatch_is_bound, research_shared_lease_fds

    if not research_dispatch_is_bound(approved_plan_sha, output):
        raise ValueError("canonical_research_requires_shared_worker_dispatch")
    _require_open_window(plan, dispatch=True)
    transport = common_transport(request, plan, approved_plan_sha, lane_start_sequence)
    root = plain_path(Path(output) / request["run_id"])
    root.mkdir(mode=0o700, exist_ok=False)
    durable_json(root / "PLAN.json", plan, exclusive=True)
    durable_json(root / "COMMON_TRANSPORT.json", transport, exclusive=True)
    lease_fd, = research_shared_lease_fds()
    _run_common(request["common_research"], transport, root / "common", lease_fd=lease_fd)
    return _materialize_result(request, plan, root, transport)
