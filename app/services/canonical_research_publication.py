"""Readback checks for the common engine's sealed exact-research publication."""

import json
from copy import deepcopy
from pathlib import Path
import re

from app.services.common_research_policy import (COMMON_ENGINE, COMMON_STAGES, valid_provider_scope,
    EXECUTION_FIELDS, execution_fields, research_execution, common_stages)
from app.services.dated_research_model import _timestamp, digest, encoded, stock_chart_reference
from app.services.market_session import KR_EXCHANGES, US_EXCHANGES
from app.services.research_artifact_budget import plain_path
from app.services.research_holder_context import bound_common_holder_context, validate_common_holder


CONTRACT = COMMON_ENGINE
RESULT_CONTRACT = "tm-exact-research-result-v1"
PHASES = COMMON_STAGES
SCOPE_FIELDS = {"ticker", "market", "exchange", "analysis_as_of", "run_id", "request_id", "execution_window",
                "provider_caps", "max_http", "stock_receipt_sha256", "context_sha256", "identity_discovery",
                "max_model_attempts", "kiwoom_lane_start_sequence"}
SHA256 = re.compile(r"[0-9a-f]{64}")
STAGE_PINS = {"response_sha256", "logical_request_sha256", "storage_record_sha256"}
STAGE_ARTIFACTS = {"request_ref", "response_ref", "response_file_sha256"}
HOLDER_ADJUDICATION = "tm-exact-holder-adjudication-v1"


def _check_hash(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _check_scope(scope, ticker):
    market = scope["market"]
    venues = {"kr": KR_EXCHANGES, "us": US_EXCHANGES}
    symbols = {"kr": r"[0-9]{6}", "us": r"[A-Z][A-Z0-9.\-]{0,11}"}
    if (set(scope) not in (SCOPE_FIELDS, SCOPE_FIELDS | EXECUTION_FIELDS)
            or market not in venues or scope["exchange"] not in venues[market]
            or scope["ticker"] != ticker or not re.fullmatch(symbols[market], ticker)
            or not re.fullmatch(r"MODEL_[A-Z][A-Z0-9_]{0,30}", scope["run_id"])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", scope["request_id"])):
        raise ValueError("canonical_research_scope_mismatch")
    research_execution(scope['max_model_attempts'], **execution_fields(scope))
    cutoff = _timestamp(scope["analysis_as_of"])
    window = scope["execution_window"]
    caps = scope["provider_caps"]
    if (not _timestamp(window["starts_at"]) <= cutoff < _timestamp(window["ends_at"])
            or not valid_provider_scope(caps, scope["max_http"])
            or type(scope["max_model_attempts"]) is not int or scope["max_model_attempts"] <= 0
            or type(scope["identity_discovery"]) is not bool):
        raise ValueError("canonical_research_scope_mismatch")
    return cutoff


def _check_holder(source, accepted, handoff, stock_name):
    envelope = source["research_context"]
    projection = source["holder_context"]
    finding = accepted["holder"]
    if envelope is None:
        if projection is not None or finding is not None:
            raise ValueError("canonical_research_unrequested_holder_context")
        return
    request = dict(source["request_scope"], stock_receipt=stock_name, research_personal_context=envelope)
    actual = bound_common_holder_context(request, handoff)
    if actual != projection or finding is None or finding["disposition"] != "CONSUMED":
        raise ValueError("canonical_research_holder_context_not_consumed")
    holder, projection_sha = finding["finding"], digest(encoded(actual))
    chart, stock = holder["chart"], actual["context"]["stock"] or {}
    if (finding["context_sha256"] != actual["sha256"] or finding["projection_sha256"] != projection_sha
            or holder["context_sha256"] != actual["sha256"] or holder["projection_sha256"] != projection_sha
            or holder["contract"] != "tm-common-private-holder-v1" or holder["state"] != "CONSUMED"
            or holder["ticker"] != request["ticker"] or not _check_hash(holder["canonical_b2_sha256"])
            or chart["receipt_reference"] != stock.get("receipt_reference") or chart["handoff_sha256"] != stock.get("handoff_sha256")
            or chart["review_evidence_ids"] != stock.get("evidence_ids", [])
            or chart["independent_view"] != actual["context"]["independent_analysis"]
            or holder["calculations"] != actual["calculations"] or holder["current"]["action"] != holder["review"]["state"]
            or validate_common_holder(holder["review"], actual) != holder["review"]):
        raise ValueError("canonical_research_holder_context_not_consumed")
    if "adjudication" in holder:
        proof = holder["adjudication"]
        output = proof.get("output", {})
        if (proof.get("contract") != HOLDER_ADJUDICATION
                or not all(_check_hash(proof.get(key)) for key in (
                    "request_context_sha256", "b2_request_sha256", "review_sha256"))
                or proof["review_sha256"] != digest(encoded(output))
                or output.get("review") != holder["review"]
                or not output.get("counterevidence")
                or holder["current"].get("reason") != "MODEL_ADJUDICATED_PRIVATE_CONTEXT"):
            raise ValueError("canonical_research_holder_adjudication_changed")


def _check_identity(source, proof, presented):
    scope = source["request_scope"]
    ticker, market = scope["ticker"], scope["market"]
    receipt, security = proof["research_scope"], proof["security"]
    official = receipt["official_receipt"]
    binding = receipt["bindings"][ticker]
    issuer_key, issuer_width = ("corp_code", 8) if market == "kr" else ("cik", 10)
    currency = "KRW" if market == "kr" else "USD"
    providers = {"opendart", "kiwoom", "official_exchange_identity"} if market == "kr" else {
        "sec_official_identity", "official_exchange_identity"
    }
    identity_sha = digest(encoded(security))
    cutoff = _timestamp(scope["analysis_as_of"])
    if (receipt["contract"] != "exact-research-source-admission-v1"
            or receipt["purpose"] != "EXACT_RESEARCH_NO_SEND" or receipt["market"] != market
            or _timestamp(receipt["cutoff"]) != cutoff or set(receipt["bindings"]) != {ticker}
            or (security["ticker"], security["country"], security["exchange"]) != (ticker, market.upper(), scope["exchange"])
            or security["identity_quality"] not in {"verified", "full"}
            or not all(_text(security[key]) for key in (
                "canonical_company_id", "canonical_security_id", "company_name", "security_type"))
            or not re.fullmatch(rf"[0-9]{{{issuer_width}}}", security[issuer_key] or "")
            or (binding["identity_sha256"], official["identity_sha256"]) != (identity_sha, identity_sha)
            or (binding["currency"], official["currency"]) != (currency, currency)
            or binding["issuer_id"] != security["canonical_company_id"]
            or binding["security_id"] != security["canonical_security_id"]
            or any(binding[key] != security[key] for key in ("exchange", "security_type", "share_class"))
            or official["provider"] not in providers or _timestamp(official["received_at"]) > cutoff
            or not all(_check_hash(official[key]) for key in ("raw_sha256", "owner_receipt_sha256"))):
        raise ValueError("canonical_research_official_identity_mismatch")
    approved = receipt["scope"]
    context = source["research_context"]
    window = scope["execution_window"]
    if (execution_fields(approved) != execution_fields(scope)
            or any(approved[key] != scope[key] for key in ("ticker", "market", "exchange", "request_id", "provider_caps",
            "max_http", "max_model_attempts", "identity_discovery", "kiwoom_lane_start_sequence", "context_sha256",
            "stock_receipt_sha256"))
            or _timestamp(approved["analysis_as_of"]) != cutoff
            or any(_timestamp(approved[key]) != _timestamp(window[key]) for key in ("starts_at", "ends_at"))
            or receipt["calendar"]["target"] != window["completed_session"]
            or approved["approval_plan_sha256"] != source["approved_plan_sha256"]
            or approved["request_sha256"] != source["request_sha256"]
            or approved["configuration_sha256"] != source["configuration_sha256"]
            or approved["stock_receipt_sha256"] != source["stock_receipt_sha256"]
            or approved["context_sha256"] != (context["sha256"] if context else None)):
        raise ValueError("canonical_research_source_approval_mismatch")
    accepted = proof["acceptance"]
    child = proof["child_binding"]
    if (accepted["contract"] != "same-run-admitted-research-source-v1"
            or accepted["source_admission_purpose"] != receipt["purpose"]
            or (accepted["subjects"], accepted["market"]) != ([ticker], market)
            or accepted["generation_id"] != child["run_id"] or accepted["source_generation_id"] != child["source_generation"]
            or child["source_generation"] != receipt["source_generation_id"]
            or accepted["source_sha256"] != child["consumed_source_sha256"]
            or accepted["registration_sha256"] != digest(encoded(receipt))
            or accepted["exact_research_scope_sha256"] != digest(encoded(approved))):
        raise ValueError("canonical_research_source_acceptance_mismatch")
    expected_identity = dict(ticker=ticker, market=market, exchange=scope["exchange"], company_name=security["company_name"],
        canonical_security_id=security["canonical_security_id"], issuer=security["canonical_company_id"], currency=currency,
        share_basis=security["security_type"], official_profile_sha256=official["raw_sha256"])
    if presented != expected_identity:
        raise ValueError("canonical_research_identity_projection_mismatch")
    return {"ticker": ticker, "country": market.upper(), "exchange": scope["exchange"],
            "canonical_security_id": security["canonical_security_id"], "company_name": security["company_name"],
            "official_profile_sha256": official["raw_sha256"], "source_basis": CONTRACT,
            issuer_key: security[issuer_key]}


def registration_identity(source, accepted):
    return _check_identity(source, accepted["source_proof"], accepted["identity"])


def _stock_reference(source, handoff):
    if handoff is None:
        return None
    scope = source["request_scope"]
    chart = stock_chart_reference(handoff, ticker=scope["ticker"], market=scope["market"],
                                  analysis_as_of=scope["analysis_as_of"])
    allowed = {None, "", scope["exchange"]}
    if scope["market"] == "kr":
        allowed.add("KRX")
    from app.services.on_demand_research import _venue

    if _venue(chart["instrument"].get("exchange")) not in allowed:
        raise ValueError("canonical_research_stock_listing_mismatch")
    return chart


def _check_terminal(scope, accepted):
    terminal = accepted["terminal"]
    child = terminal["child_binding"]
    time_domains = accepted["source_proof"]["time_domains"]
    window = scope["execution_window"]
    query = _timestamp(scope["analysis_as_of"])
    availability = _timestamp(child["cutoff"])
    proofs = accepted["stage_proofs"]
    receipts = terminal["stage_receipts"]
    messages = accepted["rendered"]["messages"]
    expected_messages = {f"MARKET_{scope['market'].upper()}", scope["ticker"]}
    phases = common_stages(scope)
    if (terminal["status"] != "RENDER_VERIFIED_NO_SEND" or terminal["normal_messages_sent"] is not False
            or terminal["failure_notifications_sent"] is not False or terminal.get("unissued")
            or child.get("limitation_subjects") or terminal.get("limitation_receipts")
            or child["market"] != scope["market"]
            or query != _timestamp(time_domains["source_query_cutoff"])
            or availability != _timestamp(time_domains["business_availability_cutoff"])
            or time_domains["run_id"] != child["source_generation"]
            or not _timestamp(window["starts_at"]) <= _timestamp(time_domains["collection_started_at"]) <= query
                   <= availability < _timestamp(window["ends_at"])
            or child["plan_sha256"] != accepted["model_plan_sha256"]
            or child != accepted["source_proof"]["child_binding"]
            or set(child["message_ids"]) != expected_messages
            or not isinstance(messages, list) or len(messages) != len(expected_messages)
            or {message["message_id"] for message in messages} != expected_messages
            or any(message["NO_SEND"] is not True or not _text(message["text"]) for message in messages)
            or not (terminal["messages_sha256"] == accepted["rendered"]["messages_sha256"] == digest(encoded(messages)))
            or terminal["messages"] != messages or not _check_hash(accepted["terminal_file"]["sha256"])
            or child.get('analysis_topology', 'CANONICAL_PRODUCTION') != scope.get('analysis_topology', 'CANONICAL_PRODUCTION')
            or [row["stage"] for row in receipts] != list(phases[1:]) or set(proofs) != set(phases[1:])):
        raise ValueError("canonical_research_stage_acceptance_incomplete")
    for row in receipts:
        stage = proofs[row["stage"]]
        if (row["status"] != "PASS" or set(stage) != STAGE_PINS | STAGE_ARTIFACTS
                or not all(_check_hash(stage[key]) and stage[key] == row[key] for key in STAGE_PINS)
                or not _check_hash(stage["response_file_sha256"])):
            raise ValueError("canonical_research_stage_proof_mismatch")
    for message in messages:
        expected_holder = accepted["holder"]["finding"] if accepted["holder"] and message["message_id"] == scope["ticker"] else None
        if (message.get("personal_holder") != expected_holder
                or expected_holder is not None and (
                    expected_holder["canonical_plan_sha256"] != message["plan_sha256"]
                    or not _check_hash(message["plan_sha256"])
                    or expected_holder["company_text_sha256"] != message["content_sha256"]
                    or message["content_sha256"] != digest(encoded(message["text"])))):
            raise ValueError("canonical_research_rendered_holder_mismatch")


def validate_publication(source, accepted, handoff, *, ticker, stock_name, accepted_sha256):
    """Verify the publication handoff without reconstructing or rerunning any model stage."""
    scope = source["request_scope"]
    _check_scope(scope, ticker)
    expected_stock_sha = digest(encoded(handoff)) if handoff is not None else None
    if (accepted["contract"] != RESULT_CONTRACT or accepted["status"] != "ACCEPTED_RESEARCH"
            or accepted["NO_SEND"] is not True or accepted["request_scope"] != scope
            or source["request_sha256"] != accepted["request_sha256"]
            or source["approved_plan_sha256"] != accepted["approval_plan_sha256"]
            or source["configuration_sha256"] != accepted["configuration_sha256"]
            or source["stock_receipt_sha256"] != expected_stock_sha
            or source["accepted_sha256"] != accepted_sha256
            or accepted["source_sha256"] != digest(encoded(accepted["source_proof"]))
            or not all(_check_hash(key) for key in (
                accepted_sha256, source["request_sha256"], source["approved_plan_sha256"],
                source["configuration_sha256"], accepted["source_sha256"], accepted["model_plan_sha256"]))):
        raise ValueError("canonical_research_publication_binding_changed")
    _check_terminal(scope, accepted)
    _check_artifact_paths(accepted, _cycle_path(accepted["terminal"]))
    identity = registration_identity(source, accepted)
    if (chart := _stock_reference(source, handoff)) is not None:
        security_id = chart["identity"]["thesis_security_id"]
        if security_id and security_id != identity["canonical_security_id"]:
            raise ValueError("canonical_research_stock_identity_mismatch")
    _check_holder(source, accepted, handoff, stock_name)


def _cycle_path(terminal):
    run_id = terminal["child_binding"]["run_id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", run_id):
        raise ValueError("canonical_research_artifact_run_id_invalid")
    return Path("unified-snapshot-runs") / run_id


def _check_artifact_paths(accepted, cycle):
    if accepted["terminal_file"]["path"] != (cycle / "terminal.json").as_posix():
        raise ValueError("canonical_research_terminal_path_changed")
    for stage, pins in accepted["stage_proofs"].items():
        directory = cycle / stage.lower()
        if (pins["request_ref"] != (directory / "request.json").as_posix()
                or pins["response_ref"] != (directory / "response.json").as_posix()):
            raise ValueError("canonical_research_stage_path_changed")


def validate_stage_artifacts(accepted, common_directory, *, require_holder_adjudication=False, engine_config=None):
    """Use the existing canonical storage readers at the producer/Publisher boundary."""
    from app.services.research_request_storage import load_stage_request, load_stage_response

    root = plain_path(Path(common_directory))
    terminal = accepted["terminal"]
    cycle = _cycle_path(terminal)
    _check_artifact_paths(accepted, cycle)
    terminal_pin = accepted["terminal_file"]
    raw = plain_path(root / terminal_pin["path"]).read_bytes()
    if digest(raw) != terminal_pin["sha256"] or json.loads(raw) != terminal:
        raise ValueError("canonical_research_terminal_artifact_changed")
    admission = json.loads(plain_path(root / "source/exact-research-admission.json").read_bytes())
    if admission != accepted["source_proof"]["research_scope"]:
        raise ValueError("canonical_research_admission_artifact_changed")
    outputs = {}
    integrated = accepted['request_scope'].get('analysis_topology') == 'INTEGRATED_ANALYSIS_V1'
    for stage in common_stages(accepted['request_scope'])[1:]:
        pins = accepted["stage_proofs"][stage]
        request = load_stage_request(root / pins["request_ref"], expected_logical_sha256=pins["logical_request_sha256"],
                                     expected_storage_sha256=pins["storage_record_sha256"])
        path = plain_path(root / pins["response_ref"])
        response = load_stage_response(path, request)
        if (request["inputs"] != outputs or request["snapshot"]["child_binding"] != terminal["child_binding"]
                or digest(path.read_bytes()) != pins["response_file_sha256"]
                or digest(encoded(response)) != pins["response_sha256"]):
            raise ValueError("canonical_research_stage_artifact_changed")
        outputs[stage] = response
    validated = outputs["VALIDATE"]["output"]
    messages = accepted["rendered"]["messages"]
    if (outputs["RENDER"]["output"]["messages"] != messages or validated["content_sha256"] != digest(encoded(messages))
            or validated["message_count"] != len(messages)):
        raise ValueError("canonical_research_validated_render_changed")
    if integrated:
        from scripts.common_research_execution import cold_integrated_readback
        cold_integrated_readback(accepted, root, engine_config)
    if holder := accepted["holder"]:
        ticker = accepted["request_scope"]["ticker"]
        stage = 'INVESTMENT_DECISION' if integrated else 'B2'
        row = outputs[stage]['output']['rows'][ticker]
        accepted_b2 = row['result']
        if holder["finding"]["canonical_b2_sha256"] != digest(encoded(accepted_b2)):
            raise ValueError("canonical_research_holder_b2_binding_changed")
        proof = holder["finding"].get("adjudication")
        if proof is None:
            if require_holder_adjudication:
                raise ValueError("canonical_research_holder_model_adjudication_missing")
            return
        if integrated:
            _check_integrated_holder_model_artifacts(root / cycle / stage.lower() / ticker,
                holder['finding'], accepted_b2, row)
        else:
            _check_holder_model_artifacts(root / cycle / "b2" / ticker, holder['finding'], accepted_b2, row)


def _holder_wire_matches(semantic, wire, removed, path='/personal_holder_context'):
    """Permit only declared custody-hash omissions, never private analytic content."""
    custody = {
        'acquisition_sha256', 'actual_final_view_sha256', 'authority_manifest_sha256', 'binding_sha256',
        'blocker_census_receipt_sha256', 'canonical_fact_sha256', 'catalog_sha256', 'claim_parent_binding_sha256',
        'context_sha256', 'core_binding_sha256', 'coverage_receipt_sha256', 'current_input_expectation_sha256',
        'current_source_family_receipts_sha256', 'current_source_policy_sha256', 'emitted_claims_sha256',
        'emitted_evidence_serialized_sha256', 'emitted_evidence_sha256', 'expectation_sha256',
        'expected_final_view_sha256', 'expected_source_metadata_sha256', 'fact_sha256', 'intermediate_claims_sha256',
        'intermediate_evidence_serialized_sha256', 'intermediate_receipt_sha256',
        'legacy_context_backend_audit_sha256', 'model_permission_view_sha256', 'parent_authority_sha256',
        'permission_derivation_sha256', 'policy_sha256', 'projection_sha256', 'quality_sha256',
        'raw_source_metadata_sha256', 'selected_owner_sha256', 'source_binding_sha256', 'source_hash',
        'source_market_sha256', 'source_metadata_sha256', 'source_session_sha256', 'source_sha256',
        'source_use_binding_sha256', 'source_view_receipt_sha256', 'source_window_sha256',
        'validated_source_metadata_sha256', 'valuation_view_sha256',
    }
    if isinstance(semantic, dict):
        if not isinstance(wire, dict) or set(wire)-set(semantic):
            return False
        for key, value in semantic.items():
            pointer=path+'/'+str(key).replace('~','~0').replace('/','~1')
            if key not in wire:
                if (key not in custody or not _check_hash(value)
                        or removed.get(pointer) != 'BACKEND_CUSTODY_HASH'):
                    return False
            elif not _holder_wire_matches(value, wire[key], removed, pointer):
                return False
        return True
    if isinstance(semantic, list):
        return (isinstance(wire,list) and len(semantic)==len(wire)
                and all(_holder_wire_matches(a,b,removed,path+'/'+str(i))
                        for i,(a,b) in enumerate(zip(semantic,wire,strict=True))))
    return type(semantic) is type(wire) and semantic==wire


def _check_holder_model_artifacts(directory, holder, accepted_b2, row):
    """Bind the private finding to actual B2 input and accepted raw response.

    The common engine owns semantic validation. The publisher checks its original
    request/authorization/raw custody rather than treating a rendered annotation
    or a self-reported context use as evidence of model consumption.
    """
    def read(name):
        return json.loads(plain_path(directory / name).read_bytes())

    proof = holder["adjudication"]
    request, auth = read("request.json"), read("authorization.json")
    semantic = request.get("semantic_input", request["provider_request"]["input"])
    private = semantic.get("personal_holder_context")
    if private is not None and holder.get('quantitative_context') != private.get('quantitative_context'):
        raise ValueError('canonical_research_holder_quantitative_context_changed')
    adjudicated = accepted_b2.get("output", {}).get("new_buyer_shadow", {}).get("personal_holder_review")
    projection = request.get('input_projection') or {}
    if not _holder_wire_matches(private, request['provider_request']['input'].get('personal_holder_context'),
                                projection.get('removed_fields', {})):
        raise ValueError('canonical_research_holder_model_wire_context_changed')
    if 'semantic_input' in request and (projection.get('contract') != 'monitoring-model-input-projection-v1'
            or projection.get('stage') != 'B2'
            or projection.get('validation_context_sha256') != digest(encoded(semantic))
            or projection.get('wire_context_sha256') != digest(encoded(request['provider_request']['input']))
            or projection.get('payload_sha256') != digest(encoded(request['provider_request']))):
        raise ValueError('canonical_research_holder_model_projection_changed')
    if (private is None or adjudicated is None or proof.get("contract") != HOLDER_ADJUDICATION
            or proof.get("b2_request_sha256") != digest(encoded(request))
            or proof.get("request_context_sha256") != digest(encoded(private))
            or private.get("contract") != HOLDER_ADJUDICATION
            or private.get("context_sha256") != holder["context_sha256"]
            or private.get("projection_sha256") != holder["projection_sha256"]
            or digest(encoded(private["projection"])) != holder["projection_sha256"]
            or digest(encoded(private["projection"]["context"])) != holder["context_sha256"]
            or proof.get("output") != adjudicated or adjudicated.get("review") != holder["review"]
            or proof.get("review_sha256") != digest(encoded(adjudicated))
            or auth != row["authorization"]
            or accepted_b2["authorization_sha256"] != digest(encoded(auth))
            or auth["request_sha256"] != request["request_sha256"]
            or accepted_b2["request_sha256"] != request["request_sha256"]
            or request["request_sha256"] != digest(encoded(request["provider_request"]))
            or request["receipt_sha256"] != digest(encoded({k:v for k,v in request.items() if k != "receipt_sha256"}))
            or read("accepted.json") != accepted_b2
            or accepted_b2["output_sha256"] != digest(encoded(accepted_b2["output"]))):
        raise ValueError("canonical_research_holder_model_artifact_changed")
    from app.services.research_b2_attempt_readback import accepted_attempt
    attempt = accepted_attempt(directory, accepted_b2, auth, request, read=read)
    prefix = "attempt-" + str(attempt["ordinal"])
    raw = plain_path(directory / prefix / "response.raw").read_bytes()
    wire = json.loads(raw)
    expected_wire = accepted_b2.get("wire_output", accepted_b2["output"])
    if (wire != expected_wire or digest(raw) != attempt["raw_sha256"]
            or wire.get('new_buyer_shadow', {}).get('personal_holder_review') != adjudicated
            or read(prefix + "/receipt.json") != attempt
            or attempt["classification"] != "ACCEPTED"
            or attempt["request_sha256"] != auth["request_sha256"]
            or attempt["authorization_sha256"] != digest(encoded(auth))):
        raise ValueError("canonical_research_holder_model_raw_changed")
    if "semantic_input" in request and request["semantic_input_sha256"] != digest(encoded(semantic)):
        raise ValueError("canonical_research_holder_model_context_changed")


def _check_integrated_holder_model_artifacts(directory, holder, accepted_b2, row):
    """Bind a holder finding to the DECISION input proven by the cold reader.

    The derived request is a rendering view. It is never presented as a saved
    B2 authorization, and no synthetic B2 request or raw-response file is made.
    """
    def read(name):
        return json.loads(plain_path(directory / name).read_bytes())

    prepared = read('integrated-build.json')
    request = read('derived-request.json')
    private = request.get('semantic_input', request['provider_request']['input']).get('personal_holder_context')
    wire = request['provider_request']['input'].get('personal_holder_context')
    projection = request.get('input_projection') or {}
    if private is None or wire is None or not _holder_wire_matches(
            private, wire, projection.get('removed_fields', {})):
        raise ValueError('canonical_research_holder_model_wire_context_changed')
    original_wire = deepcopy(wire)
    version = prepared['context'].get('holder_quantitative_input_version')
    if version is not None:
        # Cold readback independently recomputes the neutral root with the
        # engine's existing arithmetic owner and verifies the selected option.
        # Here also bind the exact saved wire option to this rendered finding;
        # do not discard any selected-scenario calculations to make it match.
        derived = read('derived-decision.json')
        choice = derived['b_row']['tactical_choice']
        options = prepared['context'].get('tactical_options', [])
        selected = [option for option in options if option.get('tactical_choice') == choice]
        root_quantitative = (prepared['context'].get('personal_holder_context') or {}).get('quantitative_context')
        if (version != 'integrated-holder-quantitative-options-v1'
                or derived['b2_request'] != request or len(selected) != 1
                or selected[0].get('personal_holder_quantitative_context') != wire.get('quantitative_context')
                or not isinstance(root_quantitative, dict)
                or root_quantitative.get('selected_entry_scenario') != {}
                or root_quantitative.get('reference_price') != wire['quantitative_context']['reference_price']):
            raise ValueError('canonical_research_integrated_holder_option_changed')
        original_wire['quantitative_context'] = root_quantitative
    elif isinstance(original_wire.get('quantitative_context'), dict):
        # Historical inputs are checked as originally stored, never upgraded or
        # rewritten. They did not carry the new per-option quantitative proof.
        original_wire['quantitative_context'].pop('selected_entry_scenario', None)
    if prepared['context'].get('personal_holder_context') != original_wire:
        raise ValueError('canonical_research_integrated_holder_input_changed')
    proof = holder['adjudication']
    adjudicated = accepted_b2['output']['new_buyer_shadow'].get('personal_holder_review')
    receipt = read('render-receipt.json')
    if (receipt != row.get('render_receipt')
            or receipt.get('model_dispatch_authority') is not False
            or receipt.get('separate_b2_model_call') is not False
            or proof.get('contract') != HOLDER_ADJUDICATION
            or proof.get('b2_request_sha256') != digest(encoded(request))
            or proof.get('request_context_sha256') != digest(encoded(private))
            or private.get('context_sha256') != holder['context_sha256']
            or private.get('projection_sha256') != holder['projection_sha256']
            or digest(encoded(private['projection'])) != holder['projection_sha256']
            or digest(encoded(private['projection']['context'])) != holder['context_sha256']
            or adjudicated is None or proof.get('output') != adjudicated
            or proof.get('review_sha256') != digest(encoded(adjudicated))
            or adjudicated.get('review') != holder['review']
            or holder.get('quantitative_context') != private.get('quantitative_context')
            or read('accepted.json') != accepted_b2
            or holder['canonical_b2_sha256'] != digest(encoded(accepted_b2))):
        raise ValueError('canonical_research_integrated_holder_artifact_changed')


def _holder_readback(source, accepted):
    if (projection := source["holder_context"]) is None:
        return {}
    finding = accepted["holder"]["finding"]
    adjudicated = "adjudication" in finding
    return dict(research_context=dict(sha256=projection["sha256"],
                                     state="CONSUMED" if adjudicated else "LEGACY_CONTEXT_ONLY"),
                holder_research=dict(model=finding["review"] if adjudicated else None,
                                     legacy_projection=None if adjudicated else finding["review"],
                                     calculations=projection["calculations"],
                                     finding=accepted["holder"]["finding"],
                                     scope="USER_SUPPLIED_RESEARCH_ONLY"))


def public_readback(entry, source, accepted, handoff):
    scope = source["request_scope"]
    reference, ticker, cutoff = (scope[key] for key in ("run_id", "ticker", "analysis_as_of"))
    chart = _stock_reference(source, handoff)
    if chart:
        chart["evidence_refs"] = [{key: value for key, value in item.items() if key != "data"}
                                  for item in handoff["handoff"]["evidence"]]
    return dict(
        status="RESEARCH_RESULT_READY", ticker=ticker, research_reference=reference, analysis_as_of=cutoff,
        captured_through=accepted["source_proof"]["time_domains"]["business_availability_cutoff"],
        result_contract=accepted["contract"], accepted_sha256=entry["accepted"]["sha256"],
        input_sha256=entry["input"]["sha256"], stock=chart,
        stored_model=dict(research_reference=reference, acceptance_status="ACCEPTED", stage="RENDER"),
        canonical_research=dict(source_sha256=accepted["source_sha256"], model_plan_sha256=accepted["model_plan_sha256"],
                                rendered=accepted["rendered"], phases=list(common_stages(scope))),
        model_executed_during_this_call=False, new_model_executed=False, actual_holdings="NOT_ACCESSED",
        monitoring="NOT_ACCESSED", missing=[], NO_SEND=True, **_holder_readback(source, accepted),
    )
