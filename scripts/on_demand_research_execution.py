"""Compile dated research requests and preserve historical result readback."""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

from app.services.bounded_financial_acquisition import DART, DOMESTIC, FOREIGN
from app.services.common_research_policy import COMMON_ENGINE, COMMON_STAGES, common_profile, execution_window_budget
from app.services.dated_research_model import (
    CompanySubjectNotInArchive, build_prompt, digest, encoded, load_bound_view, render_no_send, stock_chart_reference,
)
from app.services.on_demand_research import _cutoff, _venue, prepare_research_request
from app.services.research_artifact_budget import plain_path
from app.services.research_holder_context import bound_holder_context
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.stock_chart_saved_research import read_pinned, saved_ticker_research
from app.services.unified_run_artifacts import durable_bytes, durable_json
from scripts.dated_research_dispatch import INTERNAL_USAGE, PROFILE, STAGES, prepare_bound_input, run_stages


SOURCE_SLOTS = {"financials", "business", "valuation", "ohlcv"}
REFERENCE = re.compile(r"MODEL_[A-Z][A-Z0-9_]{0,30}")


def _window(request, market, cutoff):
    recovery = request.get("citation_recovery") is not None
    if "execution_window" not in request:
        return None
    from app.services.vnext_public_capture import target_session

    chosen = request["execution_window"]
    start, end = (_cutoff(chosen[key]) for key in ("starts_at", "ends_at"))
    session, _ = target_session(market, cutoff)
    valid = cutoff <= start < end <= start + timedelta(hours=1) if recovery else start < cutoff <= end
    if not valid or str(session) != chosen["completed_session"]:
        raise ValueError("research_window_or_completed_session_mismatch")
    return dict(starts_at=start.isoformat(), ends_at=end.isoformat(), completed_session=str(session))


def _common_dispatch_start(plan):
    from app.services.common_research_policy import STANDING_IDENTITY_SECONDS, STANDING_RESEARCH

    cutoff = _cutoff(plan["analysis_as_of"])
    if plan.get("identity_discovery") is True:
        lead = STANDING_IDENTITY_SECONDS if plan.get("model_internal_usage") == STANDING_RESEARCH else 30
        return max(_cutoff(plan["execution_window"]["starts_at"]), cutoff - timedelta(seconds=lead))
    return cutoff


def _require_open_window(plan, *, dispatch=False):
    window = plan["execution_window"]
    if window is None:
        raise ValueError("explicit_execution_window_required")
    now = datetime.now(timezone.utc)
    if plan.get("engine_version") == COMMON_ENGINE and dispatch:
        if not _common_dispatch_start(plan) <= now < _cutoff(window["ends_at"]):
            raise ValueError("approved_common_research_window_closed")
    elif plan.get("citation_recovery"):
        if not _cutoff(window["starts_at"]) <= now <= _cutoff(window["ends_at"]) - timedelta(seconds=PROFILE.timeout_seconds):
            raise ValueError("approved_recovery_window_closed")
    elif not _cutoff(window["starts_at"]) <= now < _cutoff(plan["analysis_as_of"]):
        raise ValueError("approved_source_window_closed")


def compile_plan(request, *, output=None):
    ticker = request["ticker"]
    market = request["market"]
    as_of = _cutoff(request["analysis_as_of"])
    exchange = _venue(request["exchange"])
    preview = prepare_research_request(ticker=ticker, market=market, exchange=exchange,
                                       analysis_as_of=as_of.isoformat())
    if ticker != preview["ticker"] or market != preview["market"] or exchange != request["exchange"]:
        raise ValueError("exact_research_symbol_market_and_exchange_required")
    generation = request["run_id"]
    if not REFERENCE.fullmatch(generation):
        raise ValueError("invalid_research_generation")
    if request.get("engine_version") == COMMON_ENGINE:
        profile = common_profile(request["common_research"], market)
        window = _window(request, market, as_of)
        if profile is None or window is None or not request.get("request_id") or any(request.get(key) for key in (
            "citation_recovery", "live_stock_receipt_dir", "live_sources", "official_identity", "model_binary",
            "original_financial", "company_archive", "research_reference",
        )):
            raise ValueError("exact_common_research_scope_required")
        from app.services.research_holder_context import bound_common_holder_context

        stock = _stock(request)
        context = bound_common_holder_context(request, stock)
        return dict(
            engine_version=COMMON_ENGINE, ticker=ticker, market=market, exchange=exchange, run_id=generation,
            analysis_as_of=as_of.isoformat(), execution_window=window, completed_session=window["completed_session"],
            output_root=str(plain_path(Path(output).absolute())) if output is not None else None,
            request_sha256=digest(encoded(request)), stock_receipt_sha256=request.get("stock_receipt_sha256"),
            research_context_sha256=context["sha256"] if context else None,
            live_sources=["market", "financials", "business", "valuation", "ohlcv"],
            maximum_provider_physical_http=profile["maximum_provider_physical_http"],
            stock_mcp_latest=0, approval_requires_official_identity=False,
            identity_discovery=profile["identity_discovery"], model_stages=list(COMMON_STAGES[1:6]),
            model_profile=dict(model="gpt-6.1-sol", reasoning_effort="high", timeout_seconds=300 if profile["maximum_model_attempts"] == 15 else 600,
                               **(dict(outer_timeout_retries=2, maximum_attempts_per_context=3,
                                       inter_call_seconds=15) if profile["maximum_model_attempts"] == 15 else {}),
                               maximum_prompt_bytes=640 * 1024, maximum_schema_bytes=384 * 1024,
                               owner="COMMON_ENGINE"),
            execution_window_budget=execution_window_budget(
                window, market=market, maximum_model_attempts=profile['maximum_model_attempts']),
            model_internal_usage=profile.get("authority", "EXACT_LOCAL_COST_APPROVAL"),
            maximum_model_attempts=profile["maximum_model_attempts"],
            NO_SEND=True,
        )
    slots = request.get("live_sources", [])
    if not isinstance(slots, list) or any(slot not in SOURCE_SLOTS for slot in slots) or len(slots) != len(set(slots)):
        raise ValueError("unsupported_or_duplicate_live_source")
    if "business" in slots:
        filing = request.get("business_filing", {})
        selected = request.get("business_from_selected_filing") is True and not filing and "financials" in slots
        if (market != "kr" or not selected and (not re.fullmatch(r"[0-9]{14}", filing.get("receipt_no", ""))
                                                     or not filing.get("filing_date"))):
            raise ValueError("dated_dart_business_filing_required")
    if (request.get("research_reference") and (slots or request.get("company_archive") or request.get("original_financial"))
            or request.get("company_archive") and request.get("original_financial")):
        raise ValueError("one_original_research_source_required")
    if request.get("issuer_type", "domestic_us") not in {"domestic_us", "foreign_private_issuer", "adr"}:
        raise ValueError("unknown_sec_issuer_kind")
    financial = (DART.maximum_logical if market == "kr" else DOMESTIC.maximum_logical
                 if request.get("issuer_type", "domestic_us") == "domestic_us" else
                 FOREIGN.discovery + FOREIGN.companyfacts + 3 * (FOREIGN.documents_per_filing + FOREIGN.indexes_per_filing))
    providers = {}
    if "financials" in slots:
        providers["OpenDART" if market == "kr" else "SEC"] = financial
    if "business" in slots:
        providers["DART public"] = 2
    if "valuation" in slots:
        providers["Kiwoom" if market == "kr" else "Finnhub"] = 7 if market == "kr" else 2
    ohlcv_cap = request.get("ohlcv_maximum_physical", 44)
    if type(ohlcv_cap) is not int or not 1 <= ohlcv_cap <= 44:
        raise ValueError("invalid_ohlcv_physical_cap")
    if "ohlcv" in slots:
        providers["Kiwoom"] = providers.get("Kiwoom", 0) + ohlcv_cap
    identity = None
    identity_http = 0
    if slots and request.get("official_identity"):
        from app.services.on_demand_research_sources import official_identity

        security, _ = official_identity(request)
        identity = {key: security[key] for key in ("canonical_security_id", "exchange", "country")}
        identity["issuer"] = security.get("corp_code") or security.get("cik")
    elif slots and market == "kr" and request.get("retained_dart_issuer_map"):
        from app.services.on_demand_research_sources import retained_dart_issuer

        company = retained_dart_issuer(request)
        identity = dict(issuer=company.corp_code, ticker=ticker, exchange=exchange, status="PROFILE_PENDING")
        providers["OpenDART"] = providers.get("OpenDART", 0) + 1
        identity_http = 1
    window = _window(request, market, as_of)
    needs_stock = bool(request.get("live_stock_receipt_dir"))
    if needs_stock and (not slots or request.get("stock_receipt") or window is None
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{7,79}", request.get("stock_request_id", ""))):
        raise ValueError("exact_live_stock_handoff_scope_required")
    recovery = request.get("citation_recovery")
    if recovery is not None and (not isinstance(recovery,dict) or market != "kr" or window is None or slots
            or needs_stock or any(request.get(key) for key in ("research_reference","company_archive",
                "original_financial","official_identity","retained_dart_issuer_map"))):
        raise ValueError("citation_recovery_requires_preserved_sources_only")
    context = None
    if request.get("research_personal_context") is not None:
        if recovery is not None or needs_stock or request.get("research_reference"):
            raise ValueError("personal_context_requires_original_research_and_stored_receipt")
        context = bound_holder_context(request, _stock(request))
    plan = dict(ticker=ticker, market=market, exchange=exchange, analysis_as_of=as_of.isoformat(), run_id=generation,
                output_root=str(plain_path(Path(output).absolute())) if output is not None else None,
                request_sha256=digest(encoded(request)), live_sources=slots, financial_reader_max=financial,
                maximum_provider_physical_http=providers, ohlcv_local_http=4 if "ohlcv" in slots else 0,
                ohlcv_maximum_physical=ohlcv_cap if "ohlcv" in slots else 0,
                official_identity=identity, approval_requires_official_identity=bool(slots and identity is None),
                execution_window=window, completed_session=window["completed_session"] if window else None,
                stock_mcp_latest=int(needs_stock), stock_maximum_kiwoom_http=40 if needs_stock else 0,
                stock_request_id=request.get("stock_request_id"),
                retry=0, NO_SEND=True, retained_kis_fy1_only=True, identity_collection_in_this_run=identity_http,
                model_profile=PROFILE.model_request(), model_stages=list(STAGES), model_internal_usage=INTERNAL_USAGE)
    if recovery is not None:
        plan.update(citation_recovery=recovery, recovery_adjudication=request["recovery_adjudication"],
                    model_stages=["ADJUDICATION"])
    if context is not None:
        plan["research_context_sha256"] = context["sha256"]
    return plan


def _stock(request):
    name, root = request.get("stock_receipt"), request.get("stock_receipt_dir")
    if (name is None) != (root is None):
        raise ValueError("stock_receipt_pin_and_root_required_together")
    if name is None:
        return None
    record = load_handoff_receipt(name, artifact_dir=root)
    if request.get("stock_receipt_sha256") and digest(encoded(record)) != request["stock_receipt_sha256"]:
        raise ValueError("stock_receipt_pin_mismatch")
    chart = stock_chart_reference(record, ticker=request["ticker"], market=request["market"],
                                  analysis_as_of=request["analysis_as_of"])
    accepted = {"", request["exchange"]}
    if request["market"] == "kr":
        accepted.add("KRX")
    if _venue(chart["instrument"].get("exchange")) not in accepted:
        raise ValueError("stock_exchange_mismatch")
    return record


def _preserved(request):
    if request.get("company_archive"):
        archive = request["company_archive"]
        try:
            view, binding = load_bound_view(plain_path(archive["path"]), expected_zip_sha256=archive["sha256"],
                                            ticker=request["ticker"])
        except CompanySubjectNotInArchive:
            return None
        if view["market"] != request["market"] or _cutoff(view["as_of"]) > _cutoff(request["analysis_as_of"]):
            raise ValueError("sealed_company_market_or_cutoff_mismatch")
        return view, binding
    if request.get("original_financial"):
        from app.services.on_demand_research_sources import replay_financial, dated_input

        evidence = replay_financial(request)
        return dated_input(request, evidence)
    return None


def _descriptor(path):
    return dict(path=str(path), sha256=digest(path.read_bytes()))


def _identity_result(request, plan, plan_sha, *, runner=None):
    from app.config import get_settings
    from app.services.on_demand_research_sources import capture_dart_identity, official_identity
    from app.services.vnext_public_capture import safe_error

    directory = plain_path(Path(plan["output_root"]) / (plan["run_id"] + ".identity"))
    result = directory / "RESULT.json"
    if directory.exists():
        if not result.is_file():
            return dict(status="IDENTITY_ALREADY_CLAIMED")
        receipt = json.loads(plain_path(result).read_bytes())
        if receipt["plan_sha256"] != plan_sha:
            raise ValueError("identity_generation_reuse_scope_mismatch")
        if receipt["status"] == "OFFICIAL_IDENTITY_CAPTURED":
            official_identity(dict(request, official_identity=receipt["identity"]))
        return receipt
    _require_open_window(plan)
    settings = get_settings()
    if not settings.opendart_api_key:
        raise ValueError("approved_existing_provider_configuration_missing")
    try:
        directory.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        return dict(status="IDENTITY_ALREADY_CLAIMED")
    receipt = dict(plan_sha256=plan_sha, status="PARTIAL_IDENTITY_UNAVAILABLE", physical_http=0, NO_SEND=True)
    try:
        identity = asyncio.run((runner or capture_dart_identity)(
            request, plan, directory, api_key=settings.opendart_api_key))
        official_identity(dict(request, official_identity=identity))
        receipt.update(status="OFFICIAL_IDENTITY_CAPTURED", identity=identity)
    except Exception as error:
        receipt["failure"] = safe_error(error)
    finally:
        ledger = directory / "capture/http-ledger.json"
        if ledger.is_file():
            attempts = json.loads(ledger.read_bytes())
            receipt["physical_http"] = len(attempts)
        durable_json(result, receipt, exclusive=True)
    return receipt


def prepare_approved_identity(request, *, output, approved_plan_sha, accept_internal_cost=False):
    plan = compile_plan(request, output=output)
    if approval_digest(plan, approved_plan_sha, accept_internal_cost, model_required=False) is None or plan["identity_collection_in_this_run"] != 1:
        raise ValueError("approved_single_identity_slot_required")
    return _identity_result(request, plan, approved_plan_sha)


def approval_digest(plan, approved_plan_sha, accept_internal_cost, *, model_required=True):
    actual = digest(encoded(plan))
    if approved_plan_sha is not None and (approved_plan_sha != actual or model_required and not accept_internal_cost):
        raise ValueError("exact_approval_and_cli_cost_acceptance_required")
    return approved_plan_sha


def _prepare(view, binding, stock, as_of, *, personal_context=None):
    binding = dict(binding, separate_newbuyer_fundamental_and_entry=True)
    if stock is not None:
        binding = dict(binding, stock_reference_role="RESEARCH_REFERENCE_ONLY")
    args = {} if personal_context is None else dict(personal_context=personal_context)
    return prepare_bound_input(view, binding, receipt=stock, as_of=as_of if stock else None, **args)


def _publish(root, request, prepared, run):
    recovery = request.get("citation_recovery")
    invocations = [0, 1] if recovery else [1, 1]
    if (not run["model_accepted"] or run["model_accepted_stages"] != list(STAGES)
            or [row["wrapper_invocations"] for row in run["stages"]] != invocations):
        raise ValueError("both_original_model_stages_must_be_accepted")
    response = root / "model/ADJUDICATION/response.json"
    accepted = root / "model/ADJUDICATION/accepted.json"
    if (digest(response.read_bytes()) != run["stages"][-1]["response_sha256"]
            or json.loads(response.read_bytes()) != json.loads(accepted.read_bytes())):
        raise ValueError("raw_model_acceptance_binding_changed")
    source = root / "BOUND_INPUT.json"
    bound_input = dict(research_view=prepared.view, source_binding=prepared.binding,
                       output_schema=prepared.schema, prompt_sha256=digest(prepared.prompt),
                       research_request_scope={k: request[k] for k in ("ticker", "market", "exchange", "analysis_as_of")},
                       stock_receipt_sha256=digest(encoded(prepared.receipt)) if prepared.receipt else None)
    if recovery:
        bound_input["citation_recovery"] = recovery
    if prepared.personal_context is not None:
        blind = json.loads(plain_path(root / "model/BLIND/accepted.json").read_bytes())
        prompt, schema, _ = build_prompt(prepared.view, prepared.binding, stage="ADJUDICATION", prior=blind,
                                        stock_chart_receipt=prepared.receipt, analysis_as_of=prepared.as_of,
                                        personal_context=prepared.personal_context)
        hashes = dict(prompt_sha256=digest(prompt), schema_sha256=digest(encoded(schema)))
        if any(run["stages"][-1].get(key) != value for key, value in hashes.items()):
            raise ValueError("personal_adjudication_artifact_binding_changed")
        bound_input.update(research_context=request["research_personal_context"],
                           holder_context=prepared.personal_context,
                           holder_adjudication=dict(accepted_blind=blind, **hashes))
    durable_json(source, bound_input, exclusive=True)
    stock = None
    if prepared.receipt is not None:
        source_receipt = root / request["stock_receipt"]
        durable_json(source_receipt, prepared.receipt, exclusive=True)
        stock = _descriptor(source_receipt)
    entry = dict(input=_descriptor(source), accepted=_descriptor(response), stock=stock)
    catalog = dict(research={request["ticker"]: {request["run_id"]: entry}})
    if saved_ticker_research(catalog, ticker=request["ticker"], research_reference=request["run_id"])["status"] != "RESEARCH_RESULT_READY":
        raise ValueError("new_catalog_original_reader_rejected")
    path = root / "CATALOG.json"
    durable_json(path, catalog, exclusive=True)
    return _descriptor(path)


def execute(request, *, output, approved_plan_sha=None, accept_internal_cost=False, source_runner=None,
            model_runner=None, stock_handoff=None, lane_start_sequence=None, sources_only=False,
            recovery_jobs=None):
    """Read locally by default. A pinned exact operator plan is needed before external work."""
    plan = compile_plan(request, output=output)
    plan_sha = digest(encoded(plan))
    result = dict(ticker=request["ticker"], mode="PREVIEW_ONLY", plan=plan, plan_sha256=plan_sha, NO_SEND=True,
                  financial_http=0, model_invocations=0, monitoring_registration="NOT_EXECUTED")
    approval_digest(plan, approved_plan_sha, accept_internal_cost, model_required=not sources_only)
    if plan.get("engine_version") == COMMON_ENGINE:
        from scripts.common_research_execution import execute_common_research

        if sources_only or stock_handoff is not None or recovery_jobs is not None:
            raise ValueError("exact_common_research_worker_dispatch_required")
        return execute_common_research(request, plan=plan, result=result, output=output,
                                       approved_plan_sha=approved_plan_sha, lane_start_sequence=lane_start_sequence)
    if stock_handoff is not None:
        if not approved_plan_sha or not plan["stock_mcp_latest"]:
            raise ValueError("live_stock_handoff_not_in_approved_plan")
        request = dict(request, stock_receipt=stock_handoff["name"], stock_receipt_sha256=stock_handoff["sha256"],
                       stock_receipt_dir=request["live_stock_receipt_dir"])
    if lane_start_sequence is not None:
        if not approved_plan_sha or "Kiwoom" not in plan["maximum_provider_physical_http"]:
            raise ValueError("kiwoom_lane_not_in_approved_plan")
        request = dict(request, kiwoom_lane_start_sequence=lane_start_sequence)
    if reference := request.get("research_reference"):
        args = {key: request[key] for key in ("ticker", "market", "exchange", "analysis_as_of")}
        catalog = read_pinned(request["catalog"])
        saved = prepare_research_request(**args, catalog=catalog, research_reference=reference,
            stock_receipt=request.get("stock_receipt"), stock_receipt_dir=request.get("stock_receipt_dir"))
        if not saved["saved_research"]:
            return dict(result, status=saved["status"], source_blocker=saved["source_blocker"])
        original = saved["saved_research"]
        return dict(result, status="READBACK", saved_generation=reference, model_sha256=original["original_model_sha256"],
                    citation_count=len(original["original_model"]["citations"]), no_send_message=saved["no_send_message"])

    effective_blind = None
    if plan.get("citation_recovery"):
        if sources_only or recovery_jobs is None or plain_path(Path(output)) != recovery_jobs.runs:
            raise ValueError("citation_recovery_requires_local_job_worker")
        if approved_plan_sha is None:
            return dict(result,status="APPROVAL_REQUIRED")
        _require_open_window(plan)
        child = recovery_jobs.request_record(request["citation_recovery"]["child_request_id"])
        state = recovery_jobs.read_state(child)
        if state["status"] != "RUNNING" or state.get("admitted_plan_sha256") != plan_sha:
            raise ValueError("citation_recovery_requires_new_worker_admission")
        from scripts.research_citation_recovery import verify_child

        prepared, effective_blind = verify_child(recovery_jobs, request)
    stock = prepared.receipt if effective_blind else _stock(request)
    if stock is not None and plan["stock_mcp_latest"]:
        handoff = stock["handoff"]
        if (handoff["origin"]["kind"] != "USER_SYMBOL_QUERY"
                or _cutoff(handoff["source"]["generated_at"]) < _cutoff(plan["execution_window"]["starts_at"])):
            raise ValueError("stock_handoff_outside_approved_generation")
    material = (prepared.view,prepared.binding) if effective_blind else _preserved(request)
    if approved_plan_sha is None:
        if plan["live_sources"] or not material or not material[0]["ECONOMIC_REASONING_INPUT_READY"]:
            return dict(result, status="APPROVAL_REQUIRED" if plan["live_sources"] else "MISSING_SOURCE",
                        source_blocker="OFFICIAL_IDENTITY_REQUIRED" if plan["live_sources"] and not request.get("official_identity")
                        else None)
        view, binding = material
        personal = bound_holder_context(request, stock)
        prepared = _prepare(view, binding, stock, request["analysis_as_of"], personal_context=personal)
        return dict(result, status="MODEL_NOT_RUN", input_sha256=binding["research_view_sha256"],
                    prompt_sha256=digest(prepared.prompt), source_as_of=view["as_of"])

    root = plain_path(Path(plan["output_root"]) / plan["run_id"])
    if root.exists():
        terminal = root / "RESULT.json"
        if not terminal.is_file():
            return dict(result, status="GENERATION_ALREADY_CLAIMED")
        prior = json.loads(plain_path(terminal).read_bytes())
        if prior["plan_sha256"] != plan_sha:
            raise ValueError("generation_reuse_scope_mismatch")
        if prior["status"] == "ACCEPTED_RESEARCH":
            saved = saved_ticker_research(read_pinned(prior["catalog"]), ticker=request["ticker"],
                                          research_reference=plan["run_id"])
            if saved["status"] != "RESEARCH_RESULT_READY":
                raise ValueError("accepted_catalog_readback_failed")
        return dict(prior, status="READBACK", previous_status=prior["status"],
                    previous_financial_http=prior["financial_http"], previous_model_invocations=prior["model_invocations"],
                    financial_http=0, model_invocations=0)
    if not plan.get("citation_recovery"):
        raise ValueError("new_research_requires_the_common_worker")
    if plan["live_sources"] and not request.get("official_identity") and not plan["identity_collection_in_this_run"]:
        return dict(result, status="APPROVAL_REQUIRED", source_blocker="OFFICIAL_IDENTITY_REQUIRED")
    if plan["live_sources"]:
        _require_open_window(plan)
    if plan["stock_mcp_latest"] and stock is None:
        return dict(result, status="APPROVED_STOCK_HANDOFF_PENDING")
    if plan["identity_collection_in_this_run"]:
        identity = _identity_result(request, plan, plan_sha)
        if identity["status"] != "OFFICIAL_IDENTITY_CAPTURED":
            return dict(result, status=identity["status"], identity_receipt=identity)
        request = dict(request, official_identity=identity["identity"],
                       identity_provider_physical_http={"OpenDART": identity["physical_http"]})
    if stock is not None and not request.get("stock_receipt_sha256"):
        raise ValueError("approved_stock_receipt_sha_required")
    if material:
        present = material[0]
        by_slot = {"financials": present["financial_observations"], "valuation": present["valuation"],
                   "ohlcv": present.get("dated_price_structure"),
                   "business": present["business_mechanism"]["source_context"]}
        if any(by_slot[slot] for slot in plan["live_sources"]):
            raise ValueError("use_preserved_approved_source_or_select_only_missing_slots")
    binary = plain_path(request["model_binary"]["path"])
    if not os.access(binary, os.X_OK) or _descriptor(binary) != request["model_binary"]:
        raise ValueError("approved_CLI_executable_drift")
    try:
        root.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        return dict(result, status="GENERATION_ALREADY_CLAIMED")
    result.update(mode="EXECUTE_RESEARCH")
    durable_json(root / "PLAN.json", plan, exclusive=True)
    step = "SOURCE"
    try:
        if effective_blind:
            _require_open_window(plan)
            return _finish_model(request,plan,root,material,stock,binary,result,model_runner,
                                 effective_blind=effective_blind)
        return _run_claimed(request, plan, root, material, stock, binary, result, source_runner, model_runner,
                            sources_only=sources_only)
    except Exception as error:
        from app.services.vnext_public_capture import safe_error

        if result.get("failure_step"):
            step = result.pop("failure_step")
        result.update(status=step + "_FAILED", failure=safe_error(error))
        if step == "SOURCE":
            result["financial_http"] = None
        if step == "MODEL":
            result["model_invocations"] = None
        durable_json(root / "RESULT.json", result, exclusive=True)
        return result


def _run_claimed(request, plan, root, material, stock, binary, result, source_runner, model_runner, *, sources_only=False):
    if plan["live_sources"]:
        from app.services.on_demand_research_sources import run_approved_sources
        material, source_receipt = asyncio.run((source_runner or run_approved_sources)(request, plan, root, material))
        result.update(financial_http=source_receipt["financial_http"], source_receipt=source_receipt)
    if result.get("source_receipt", {}).get("physical_count_unconfirmed"):
        result.update(status="PARTIAL_PHYSICAL_METER_UNCONFIRMED")
    elif material is None or not material[0]["ECONOMIC_REASONING_INPUT_READY"]:
        result.update(status="MISSING_SOURCE")
    elif not sources_only:
        return _finish_model(request, plan, root, material, stock, binary, result, model_runner)
    else:
        view, binding = material
        capsule = root / "APPROVED_MODEL_INPUT.json"
        durable_json(capsule, dict(view=view, binding=binding, stock=stock, stock_receipt=request.get("stock_receipt")),
                     exclusive=True)
        result.update(status="SOURCES_COLLECTED_MODEL_COST_CONFIRMATION_PENDING", model_input=_descriptor(capsule))
        durable_json(root / "SOURCES_RESULT.json", result, exclusive=True)
        return result
    durable_json(root / "RESULT.json", result, exclusive=True)
    return result


def _finish_model(request, plan, root, material, stock, binary, result, model_runner, *, effective_blind=None):
    model_seconds = len(plan["model_stages"]) * PROFILE.timeout_seconds
    if plan["execution_window"] and (datetime.now(timezone.utc) + timedelta(seconds=model_seconds)
                                       > _cutoff(plan["execution_window"]["ends_at"])):
        result.update(status="APPROVED_MODEL_WINDOW_CLOSED")
    else:
        result["failure_step"] = "INPUT"
        view, binding = material
        personal = bound_holder_context(request, stock)
        if personal is not None and personal["sha256"] != plan["research_context_sha256"]:
            raise ValueError("personal_holder_approved_context_changed")
        prepared = _prepare(view, binding, stock, request["analysis_as_of"], personal_context=personal)
        result["failure_step"] = "MODEL"
        recovery = {"effective_blind":effective_blind} if effective_blind else {}
        run = (model_runner or run_stages)(prepared, destination=root / "model", binary=binary, **recovery)
        result["model_invocations"] = sum(row["wrapper_invocations"] for row in run["stages"])
        result["model"] = run
        if run["model_accepted"]:
            result["failure_step"] = "CATALOG"
            result.update(status="ACCEPTED_RESEARCH", catalog=_publish(root, request, prepared, run))
            final = json.loads((root / "model/ADJUDICATION/accepted.json").read_bytes())
            message = render_no_send(final, **({} if personal is None else dict(personal_context=personal)))
            durable_bytes(root / "NO-SEND.md", message.encode(), exclusive=True)
        else:
            result.update(status="PARTIAL_MODEL_REJECTED")
        result.pop("failure_step", None)
    durable_json(root / "RESULT.json", result, exclusive=True)
    return result


def resume_approved_model(request, *, output, approved_plan_sha, accept_internal_cost=False):
    plan = compile_plan(request, output=output)
    if not approval_digest(plan, approved_plan_sha, accept_internal_cost):
        raise ValueError("exact_model_approval_required")
    root = plain_path(Path(plan["output_root"]) / plan["run_id"])
    if (root / "RESULT.json").is_file():
        return execute(request, output=output, approved_plan_sha=approved_plan_sha, accept_internal_cost=accept_internal_cost)
    result = json.loads((root / "SOURCES_RESULT.json").read_bytes())
    if (result["plan_sha256"] != approved_plan_sha or result["status"] != "SOURCES_COLLECTED_MODEL_COST_CONFIRMATION_PENDING"
            or result["financial_http"] is None or result["model_invocations"] != 0):
        raise ValueError("approved_model_input_scope_mismatch")
    capsule = read_pinned(result["model_input"])
    request = dict(request, stock_receipt=capsule["stock_receipt"])
    binary = plain_path(request["model_binary"]["path"])
    if not os.access(binary, os.X_OK) or _descriptor(binary) != request["model_binary"]:
        raise ValueError("approved_CLI_executable_drift")
    durable_json(root / "MODEL_INTENT.json", dict(plan_sha256=approved_plan_sha, model_input=result["model_input"]),
                 exclusive=True)
    try:
        return _finish_model(request, plan, root, (capsule["view"], capsule["binding"]), capsule["stock"], binary,
                             result, None)
    except Exception as error:
        from app.services.vnext_public_capture import safe_error

        step = result.pop("failure_step", "MODEL")
        result.update(status=step + "_FAILED", failure=safe_error(error))
        if step == "MODEL":
            result["model_invocations"] = None
        durable_json(root / "RESULT.json", result, exclusive=True)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--execute-approved", action="store_true")
    parser.add_argument("--approval-plan-sha256")
    parser.add_argument("--accept-unobservable-provider-attempts-and-credits", action="store_true")
    parser.add_argument("--prepare-approved-identity", action="store_true")
    parser.add_argument("--collect-approved-sources-only", action="store_true")
    parser.add_argument("--resume-approved-model", action="store_true")
    parser.add_argument("--stock-receipt")
    parser.add_argument("--stock-receipt-sha256")
    parser.add_argument("--lane-start-sequence", type=int)
    args = parser.parse_args()
    if args.execute_approved != bool(args.approval_plan_sha256):
        parser.error("explicit execution and exact pinned plan must be supplied together")
    os.umask(0o077)
    request = json.loads(plain_path(args.request).read_bytes())
    if args.execute_approved and (args.prepare_approved_identity or args.resume_approved_model
            or args.collect_approved_sources_only or args.stock_receipt or args.lane_start_sequence is not None):
        parser.error("new research uses the local approval queue and common worker")
    if bool(args.stock_receipt) != bool(args.stock_receipt_sha256):
        parser.error("Stock receipt reference and SHA are paired")
    run_args = dict(output=args.output, approved_plan_sha=args.approval_plan_sha256,
                    accept_internal_cost=args.accept_unobservable_provider_attempts_and_credits)
    if args.prepare_approved_identity:
        result = prepare_approved_identity(request, **run_args)
    elif args.resume_approved_model:
        result = resume_approved_model(request, **run_args)
    else:
        handoff = dict(name=args.stock_receipt, sha256=args.stock_receipt_sha256) if args.stock_receipt else None
        result = execute(request, **run_args, stock_handoff=handoff, lane_start_sequence=args.lane_start_sequence,
                         sources_only=args.collect_approved_sources_only)
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
