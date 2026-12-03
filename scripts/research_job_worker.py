"""Run one local, TTY-approved job with the existing research runner and publish its accepted result."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import partial
import json
import os
from pathlib import Path
from tempfile import mkdtemp

from app.services.dated_research_model import build_prompt, digest, encoded, validate_output
from app.services.on_demand_research import _cutoff
from app.services.research_artifact_budget import plain_path
from app.services.research_jobs import ResearchJobs, private_file
from app.services.stock_chart_saved_research import load_saved_research, read_pinned
from app.services.unified_run_artifacts import durable_bytes
from scripts.on_demand_research_execution import compile_plan, execute
from scripts.research_citation_recovery import prepare_child, verify_child
from scripts.research_execution_request import approved_run, confirm_operator_scope
from scripts.stage_research_publication import stage_publication


def _bound_result(jobs, record, admitted_sha):
    request = record["execution"]
    plan = compile_plan(request, output=jobs.runs)
    if digest(encoded(plan)) != admitted_sha:
        raise ValueError("research_job_execution_scope_changed")
    root = jobs.runs / request["run_id"]
    result = json.loads(private_file(root / "RESULT.json"))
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
    prompt,schema,refs = build_prompt(view,binding,stage="ADJUDICATION",prior=blind,**args)
    if recovery:
        inputs = adj_path.parent / "input"
        schema_raw = encoded(schema)
        if (result["plan"] != plan or digest(prompt) != stages[1]["prompt_sha256"]
                or digest(schema_raw) != stages[1]["schema_sha256"]
                or private_file(inputs / "prompt.txt") != prompt
                or private_file(inputs / "schema.json") != schema_raw):
            raise ValueError("recovery_adjudication_input_changed")
    if validate_output(adj_raw,view=view,binding=binding,stage="ADJUDICATION",catalog=refs) != final:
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
    for window in jobs.policy.get("protected_windows", []):
        if _cutoff(window["starts_at"]) < ends and starts < _cutoff(window["ends_at"]):
            raise ValueError("protected_operating_window_conflict")


@contextmanager
def _worker_lock(jobs):
    lock = jobs.root / "worker.lock"
    with os.fdopen(os.open(lock, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600), "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("one_research_job_already_running") from error
        yield


def run_one(jobs, request_id, *, executor=None, publisher=publish_result):
    with _worker_lock(jobs):
        record = jobs.request_record(request_id)
        if "monitoring_registration" in record:
            raise ValueError("monitoring_registration_requires_authorized_session")
        state = jobs.read_state(record)
        request = record["execution"]
        if not request or state["status"] == "READY":
            return jobs.status(record["selection"])
        if record["policy_sha256"] != digest(encoded(jobs.policy)):
            raise ValueError("research_job_local_policy_changed")
        scope = record["public"]["approval_plan"]["plan_sha256"]
        if digest(encoded(compile_plan(request,output=jobs.runs))) != scope:
            raise ValueError("research_job_plan_pin_changed")
        if state["status"] == "APPROVAL_REQUIRED":
            _protect_schedules(jobs,request)
            def admit(approved):
                if approved != scope:
                    raise ValueError("approval_references_different_research_job")
                _protect_schedules(jobs,request)
                jobs.state(record,"QUEUED",admitted_plan_sha256=approved)
                jobs.state(record,"RUNNING",admitted_plan_sha256=approved)

            try:
                selected_executor = executor or execute
                if request.get("citation_recovery"):
                    selected_executor = partial(selected_executor,recovery_jobs=jobs)
                result = approved_run(request,output=jobs.runs,on_approved=admit,executor=selected_executor)
            except Exception:
                if jobs.read_state(record)["status"] in {"QUEUED","RUNNING"}:
                    jobs.state(record,"FAILED",admitted_plan_sha256=scope,missing=["ORIGINAL_EXECUTION_FAILED"])
                raise
            if result["status"] != "ACCEPTED_RESEARCH":
                return jobs.state(record,"FAILED",admitted_plan_sha256=scope,missing=[result["status"]])
        elif (state.get("admitted_plan_sha256") != scope
              or state["status"] not in {"QUEUED","RUNNING"} and state.get("missing")!=["CATALOG_PUBLICATION_FAILED"]):
            return jobs.status(record["selection"])
        # Only a prior admitted job can resume publication. It never launches the runner again.
        try:
            publisher(jobs, record, scope)
        except Exception:
            return jobs.state(record,"FAILED",admitted_plan_sha256=scope,missing=["CATALOG_PUBLICATION_FAILED"])
        return jobs.state(record,"READY",missing=[])



def run_registration(jobs, request_id, *, session_scope):
    """Use the existing local TTY approval and a caller-authorized Session."""
    from sqlmodel import select

    from app.models.security import SecurityMaster
    from app.models.watchlist import WatchlistItem
    from app.schemas.thesis import MonitoringItemCreate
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
                status = "ALREADY_ACTIVE" if duplicate.active and duplicate.onboarding_state == "ACTIVE" else "ALREADY_REGISTERED"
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
    parser.add_argument("--request-id",required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recover-from", help="Prepare a new offline child from this failed request ID")
    mode.add_argument("--register", action="store_true",
                      help="Confirm and execute one saved REGISTER using the existing local operating session")
    parser.add_argument("--recovery-start",help="Start of the new approval window, with timezone")
    parser.add_argument("--recovery-end",help="End of the new approval window, with timezone")
    args=parser.parse_args()
    if bool(args.recover_from) != bool(args.recovery_start and args.recovery_end):
        parser.error("--recover-from requires both recovery window arguments")
    if not args.recover_from and (args.recovery_start or args.recovery_end):
        parser.error("recovery window arguments require --recover-from")
    policy=read_pinned({"path":str(args.policy),"sha256":args.policy_sha256})
    jobs=ResearchJobs(args.job_root,base_catalog={"path":str(args.base_catalog),"sha256":args.base_catalog_sha256},policy=policy)
    if args.recover_from:
        result = prepare_child(jobs,args.recover_from,args.request_id,args.recovery_start,args.recovery_end)
    elif args.register:
        result = run_registration(jobs, args.request_id, session_scope=_operating_registration_session)
    else:
        result = run_one(jobs,args.request_id)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
