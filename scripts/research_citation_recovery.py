"""Read a failed dated run and prepare a separately approved recovery child."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import re

from app.providers.dart_text_fallback import _strip_html
from app.services.dart_public_financial_adapter import select_index_section
from app.services.dated_research_model import build_prompt, digest, encoded, validate_output
from app.services.on_demand_research_sources import _pinned_body, dated_input, official_identity, replay_financial
from app.services.public_capture_storage import FileCaptureArchive
from app.services.research_artifact_budget import plain_path
from app.services.research_jobs import REQUEST_ID, SUBJECT, private_file
from app.services.unified_run_artifacts import durable_json
from app.services.valuation_research_preflight import replay_on_demand_research
from scripts.dated_research_dispatch import EffectiveBlind
from scripts.on_demand_research_execution import REFERENCE, _prepare, _stock, compile_plan


FAILURE = "citation_axis_ref_membership"
POLICY = "EXACT_FINANCIAL_CITATION_REF_V1"
FACT_FIELDS = ("path", "unit", "period", "basis")
SCOPE_FIELDS = ("ticker", "market", "exchange", "analysis_as_of")
PRESERVED_STOCK = ("stock_receipt", "stock_receipt_dir", "stock_receipt_sha256")


def _pinned(path, expected):
    data = plain_path(path).read_bytes()
    if digest(data) != expected:
        raise ValueError("recovery_source_pin_mismatch")
    return data


def _json(path):
    return json.loads(private_file(path))


def _pin(path):
    return dict(path=str(path), sha256=digest(private_file(path)))


def _match(citation, fact):
    return (all(citation[key] == fact[key] for key in FACT_FIELDS)
            and Decimal(str(citation["value"])) == Decimal(str(fact["value"])))


def _canonicalize(prepared, raw, security):
    # P0's exact numeric comparison and existing-axis anchor. No ref distance.
    model = json.loads(raw)
    catalog = prepared.catalog
    refs = catalog["refs"]
    unknown = [(i, c) for i, c in enumerate(model["citations"]) if c["ref"] not in refs]
    if len(unknown) != 1:
        raise ValueError("recovery_requires_one_unknown_ref")
    index, citation = unknown[0]
    if citation["path"] != "fields.current_value":
        raise ValueError("recovery_requires_original_financial_observation")
    matches = [f for f in catalog["numeric_facts"] if _match(citation,f) and refs[f["ref"]]["kind"] == "financial"]
    if len(matches) != 1:
        raise ValueError("recovery_requires_one_exact_financial_fact")
    fact, = matches
    ref = fact["ref"]
    entry = refs[ref]
    fields = entry["fields"]
    original_period = f"{fields['period_start']}/{fields['period_end']}"
    original_basis = f"{fields['statement_basis']} {fields['period_type']}"
    if (fields["source_ticker"] != security["ticker"] or fields["issuer_id"] != security["canonical_company_id"]
            or fields["currency"] != fact["unit"] or fact["period"] != original_period or fact["basis"] != original_basis
            or not fields.get("metric") or not fields.get("source_receipt")):
        raise ValueError("recovery_financial_source_scope_mismatch")
    axis = citation["axis"]
    if (ref not in model[axis]["refs"]
            or not any(other["axis"] == axis and other["ref"] == ref and i != index
                       and any(f["ref"] == ref and _match(other,f) for f in catalog["numeric_facts"])
                       for i,other in enumerate(model["citations"]))):
        raise ValueError("recovery_requires_same_original_axis_anchor")
    old_token = json.dumps(citation["ref"], ensure_ascii=False).encode()
    if raw.count(old_token) != 1:
        raise ValueError("recovery_requires_one_original_token")
    effective = raw.replace(old_token,json.dumps(ref,ensure_ascii=False).encode(),1)
    old_ref = citation["ref"]
    citation["ref"] = ref
    if json.loads(effective) != model:
        raise ValueError("recovery_changed_more_than_ref")
    return effective, dict(policy=POLICY, raw_sha=digest(raw), derived_sha=digest(effective),
        changed_json_path=f"citations[{index}].ref", old_ref=old_ref, new_ref=ref, axis=axis,
        bound_source_sha=entry["source_sha256"], filing=fields["source_receipt"], metric=fields["metric"],
        issuer=fields["issuer_id"], fact=fact)


def _archived_input(root, request, receipt, technical_sha):
    identity_root = root.with_name(root.name + ".identity")
    original_identity = _json(identity_root/"RESULT.json")
    identity = original_identity["identity"]
    if (original_identity["status"] != "OFFICIAL_IDENTITY_CAPTURED"
            or original_identity["plan_sha256"] != receipt["plan_sha256"]):
        raise ValueError("recovery_original_identity_not_bound")
    # Resolve from this archive. The original absolute path is provenance only.
    raw_identity = identity_root/"capture/raw"/identity["sha256"]
    _pinned(raw_identity,identity["sha256"])
    security, profile = official_identity(dict(request, official_identity=dict(identity,path=str(raw_identity))))

    source = _json(root/"SOURCE_RECEIPT.json")
    if source != receipt["source_receipt"] or source["physical_count_unconfirmed"]:
        raise ValueError("recovery_original_sources_not_bound")
    shas = source["source_captures"]
    financial = root/"financial"
    acquisition = _json(financial/"acquisition.json")
    captures = FileCaptureArchive.open_sealed_read_only(root/"financial-capture",
        expected_manifest_sha256=digest(private_file(root/"financial-capture/archive.json")),
        expected_capture_seal_sha256=shas["financials"])
    if captures.identities() != [security]:
        raise ValueError("recovery_financial_capture_subject_mismatch")
    receipts = {path.name:digest(private_file(path)) for path in financial.glob("request-*-attempt-1.receipt.json")}
    evidence = replay_financial(dict(request,original_financial=dict(plan=_pin(financial/"frozen-plan.json"),
        acquisition=_pin(financial/"acquisition.json"),directory=str(financial),receipts=receipts)))
    filing, = [f for f in acquisition["selected_filings"] if f["role"] == "current"]
    business_receipts = [_json(root/f"business/{i}.receipt.json") for i in (1,2)]
    if digest(encoded(business_receipts)) != shas["business"]:
        raise ValueError("recovery_business_receipts_changed")
    index, viewer = [_pinned(root/f"business/{i}.body",r["sha256"]).decode("utf-8")
                     for i,r in enumerate(business_receipts,1)]
    select_index_section(index,receipt_no=filing["receipt_no"],corp_code=security["corp_code"],
                         section_title="II. 사업의 내용")
    business_receipt = business_receipts[1]
    business = dict(ticker=request["ticker"],category="business_context",
        source_ref="dart-business:"+business_receipt["sha256"],source_sha256=business_receipt["sha256"],
        as_of=filing["receipt_date"],retrieved_at=business_receipt["captured_at"],
        content=dict(filing=filing["receipt_no"],observed_excerpt=_strip_html(viewer)[:6000]),
        interpretation="PUBLIC_DART_CHAPTER_EXCERPT_WITH_ORIGINAL_SCOPE")

    valuation = _json(root/"valuation-capture/result.json")
    archive = FileCaptureArchive.open_sealed_read_only(root/"valuation-capture",
        expected_manifest_sha256=valuation["archive_manifest_sha256"],expected_capture_seal_sha256=shas["valuation"])
    replay = replay_on_demand_research(archive,request["run_id"],cutoff=datetime.fromisoformat(request["analysis_as_of"]))
    if replay["security"] != security or replay["metrics"] != valuation["metrics"]:
        raise ValueError("recovery_valuation_source_changed")

    frames = {}
    for frame, date_key in (("daily", "last_historical_session"), ("weekly", "last_used_period_end"),
                            ("monthly", "last_used_period_end")):
        frame_receipt = _json(root / frame / "receipt.json")
        _pinned(root / frame / "response.body", frame_receipt["body_sha256"])
        frames[frame] = dict(through=frame_receipt[date_key], sha256=frame_receipt["body_sha256"])
    technology = _pinned_body(dict(path=str(root / "technical/NO_SEND.json"), sha256=technical_sha))
    technical = json.loads(technology)
    sr = dict(SR=technical["SR"],source_sha256=technical_sha,as_of=technical["daily_as_of"],
              source_observed_at=technical["observed_at"],scope="DATED_TECHNICAL_ONLY",current_price_qualified=False)
    evidence.update(business=[profile,business],valuation=valuation["metrics"],kr_valuation_capture=valuation,
                    technical=technical["model_input_preview"],sr=sr,technical_source_sha256=technical_sha,source_capture_shas=shas)
    view,binding = dated_input(request,evidence)
    return _prepare(view,binding,_stock(request),request["analysis_as_of"]), security, frames


def derive(jobs, parent_id):
    parent = jobs.request_record(parent_id)
    state = jobs.read_state(parent)
    request = parent["execution"]
    if (parent["selection"]["request_id"] != parent_id or not request or request.get("citation_recovery")
            or state.get("status") != "FAILED" or state.get("missing") != ["PARTIAL_MODEL_REJECTED"]
            or request["market"] != "kr" or not REFERENCE.fullmatch(request["run_id"])):
        raise ValueError("recovery_requires_original_failed_dated_job")
    root = plain_path(jobs.runs/request["run_id"])
    receipt = _json(root/"RESULT.json")
    plan = _json(root/"PLAN.json")
    plan_sha = digest(encoded(plan))
    if (receipt["status"] != "PARTIAL_MODEL_REJECTED" or receipt["NO_SEND"] is not True or receipt["model_invocations"] != 1
            or receipt["plan"] != plan or plan["request_sha256"] != digest(encoded(request))
            or receipt["ticker"] != request["ticker"] or plan["run_id"] != request["run_id"]
            or plan_sha != receipt["plan_sha256"] or plan_sha != parent["public"]["approval_plan"]["plan_sha256"]
            or plan_sha != state.get("admitted_plan_sha256") or state.get("research_reference") != request["run_id"]):
        raise ValueError("recovery_parent_plan_or_receipt_mismatch")
    stage_root = root/"model/BLIND"
    stage = _json(stage_root/"result.json")
    model_receipt = _json(root/"model/RESULT.json")
    if (model_receipt != receipt["model"] or model_receipt["stages"] != [stage] or model_receipt["model_accepted"]
            or stage["stage"] != "BLIND" or stage["accepted"] is not False or stage["wrapper_invocations"] != 1
            or stage["failure"] != FAILURE or (root/"model/ADJUDICATION").exists()):
        raise ValueError("recovery_requires_only_original_ref_membership_rejection")
    raw = private_file(stage_root/"response.json")
    if digest(raw) != stage["response_sha256"] or len(raw) != stage["response_bytes"]:
        raise ValueError("recovery_raw_blind_changed")
    prompt = private_file(stage_root / "input/prompt.txt")
    if digest(prompt) != stage["prompt_sha256"]:
        raise ValueError("recovery_original_frozen_input_changed")
    bound = json.loads(prompt.split(b"BOUND_RESEARCH_INPUT:\n", 1)[1])
    technical_sha = bound["evidence"]["dated_price_structure"]["source_sha256"]
    prepared, security, frames = _archived_input(root, request, receipt, technical_sha)
    if (prepared.prompt != prompt
            or encoded(prepared.schema) != private_file(stage_root/"input/schema.json")
            or digest(encoded(prepared.schema)) != stage["schema_sha256"]):
        raise ValueError("recovery_original_frozen_input_changed")
    validation = dict(view=prepared.view,binding=prepared.binding,stage="BLIND",catalog=prepared.catalog)
    try:
        validate_output(raw,**validation)
    except ValueError as error:
        if str(error) != FAILURE:
            raise ValueError("recovery_raw_has_different_validation_failure") from error
    else:
        raise ValueError("recovery_raw_already_valid")
    canonical,lineage = _canonicalize(prepared,raw,security)
    source_sha = lineage["bound_source_sha"]
    _pinned(root / "financial-capture/raw" / source_sha, source_sha)
    if not any(row["source_sha"] == source_sha and row["original_ref"] == lineage["new_ref"]
               for row in prepared.view["financial_observations"]):
        raise ValueError("recovery_financial_original_not_replayed")
    accepted = validate_output(canonical,**validation)
    lineage.update(original_request_id=parent_id,original_run_id=request["run_id"],original_plan_sha=plan_sha,
                   original_rejection_sha=digest(private_file(stage_root/"result.json")),old_failure=FAILURE,
                   bound_prompt_sha=stage["prompt_sha256"],bound_schema_sha=stage["schema_sha256"],
                   bound_view_sha=prepared.binding["research_view_sha256"],validator_verdict="EFFECTIVE_BLIND_PASS",
                   completed_session=plan["completed_session"],source_pins=prepared.binding["source_capture_shas"],
                   historical_sr_as_of=prepared.view["dated_price_structure"]["as_of"],
                   historical_frames=frames)
    return request,prepared,EffectiveBlind(canonical,accepted,lineage)


def _adjudication_pins(prepared, response, lineage):
    stock = (dict(stock_chart_receipt=prepared.receipt, analysis_as_of=prepared.as_of)
             if prepared.receipt else {})
    prompt, schema, _ = build_prompt(prepared.view, dict(prepared.binding, citation_recovery=lineage),
                                     stage="ADJUDICATION", prior=response, **stock)
    return dict(prompt_sha256=digest(prompt), schema_sha256=digest(encoded(schema)))


def draft_child(jobs, parent_id, child_id, starts_at, ends_at):
    if not re.fullmatch(REQUEST_ID,child_id) or parent_id == child_id:
        raise ValueError("distinct_recovery_child_request_required")
    parent, prepared, effective = derive(jobs,parent_id)
    lineage = dict(effective.lineage,child_request_id=child_id)
    reference = "MODEL_RECOVERY_" + digest(encoded(lineage))[:16].upper()
    execution = {key:parent[key] for key in (*SCOPE_FIELDS,*PRESERVED_STOCK) if key in parent}
    execution.update(run_id=reference,model_binary=jobs.policy["model_binary"],citation_recovery=lineage,
                     recovery_adjudication=_adjudication_pins(prepared, effective.response, lineage),
                     execution_window=dict(starts_at=starts_at,ends_at=ends_at,
                                           completed_session=lineage["completed_session"]))
    plan = compile_plan(execution,output=jobs.runs)
    selection = dict(ticker=parent["ticker"],market=parent["market"].upper(),exchange=parent["exchange"],request_id=child_id)
    result = dict(**selection,status="APPROVAL_REQUIRED",research_reference=reference,missing=[],
                  approval_plan=dict(plan_sha256=digest(encoded(plan)),maximum_provider_physical_http={},
                     stock_latest_mcp=0,model_stages=plan["model_stages"],model_profile=plan["model_profile"],
                     analysis_as_of=plan["analysis_as_of"],execution_window=plan["execution_window"]),NO_SEND=True)
    return dict(selection=selection,execution=execution,public=result,policy_sha256=digest(encoded(jobs.policy)))


def prepare_child(jobs, parent_id, child_id, starts_at, ends_at):
    record = draft_child(jobs,parent_id,child_id,starts_at,ends_at)
    path = jobs.requests/(child_id+".json")
    try:
        durable_json(path,record,exclusive=True)
    except FileExistsError:
        if jobs.request_record(child_id) != record:
            raise ValueError("research_recovery_child_request_conflict")
    return record["public"]


def verify_child(jobs, request):
    declared = request["citation_recovery"]
    child_id = declared["child_request_id"]
    child = jobs.request_record(child_id)
    original,prepared,effective = derive(jobs,declared["original_request_id"])
    effective_lineage = dict(effective.lineage,child_request_id=child_id)
    expected_ref = "MODEL_RECOVERY_" + digest(encoded(effective_lineage))[:16].upper()
    if (child["execution"] != request or child["selection"] != dict(ticker=original["ticker"],
                market=original["market"].upper(),exchange=original["exchange"],request_id=child_id)
            or child["public"]["research_reference"] != expected_ref or request["run_id"] != expected_ref
            or declared != effective_lineage or any(original.get(key) != request.get(key) for key in SCOPE_FIELDS+PRESERVED_STOCK)
            or request["model_binary"] != jobs.policy["model_binary"]):
        raise ValueError("recovery_child_lineage_changed")
    if request["recovery_adjudication"] != _adjudication_pins(prepared, effective.response, effective_lineage):
        raise ValueError("recovery_adjudication_pin_changed")
    return prepared,EffectiveBlind(effective.raw,effective.response,effective_lineage)

