"""Read server-selected, versioned research artifacts without starting research."""
from datetime import datetime
import json
from pathlib import Path
import re

from app.services import canonical_research_publication as canonical
from app.services.dated_research_model import build_prompt, digest, encoded, stock_chart_reference, validate_output
from app.services.public_capture_storage import FileCaptureArchive
from app.services.research_artifact_budget import plain_path
from app.services.research_holder_context import bound_holder_context
from app.services.research_valuation_v2 import apply_research_valuation
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.research_stock_transport_limits import (
    STANDARD_DOCUMENT_BYTES, STOCK_RECEIPT_BYTES, validate_stock_receipt_size,
)
from app.services.valuation_research_preflight import replay_on_demand_research
from app.utils.tickers import normalize_ticker

NOT_READY = "RESEARCH_NOT_READY"


def read_pinned(descriptor, *, max_bytes=STANDARD_DOCUMENT_BYTES):
    if type(max_bytes) is not int or max_bytes not in (STANDARD_DOCUMENT_BYTES, STOCK_RECEIPT_BYTES):
        raise ValueError("research_pinned_file_limit_invalid")
    path = Path(descriptor["path"])
    expected = descriptor["sha256"]
    if not path.is_absolute() or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise ValueError("research_pinned_artifact_required")
    path = plain_path(path)
    info = path.stat()
    if not path.is_file() or info.st_nlink != 1 or info.st_size > max_bytes:
        raise ValueError("research_pinned_file_required")
    raw = path.read_bytes()
    if digest(raw) != expected:
        raise ValueError("research_artifact_integrity_mismatch")
    return json.loads(raw)


def lookup_research(catalog, ticker, reference):
    return (catalog or {}).get("research", {}).get(normalize_ticker(ticker), {}).get(reference)


def load_ratio_capture(descriptor, *, as_of, ticker):
    if not descriptor:
        return None
    root = Path(descriptor["path"])
    if not root.is_absolute():
        raise ValueError("research_capture_absolute_path_required")
    archive = FileCaptureArchive.open_sealed_read_only(
        root, expected_manifest_sha256=descriptor["manifest_sha256"],
        expected_capture_seal_sha256=descriptor["seal_sha256"],
    )
    if [row["ticker"] for row in archive.identities()] != [ticker]:
        raise ValueError("research_capture_subject_mismatch")
    return replay_on_demand_research(archive, descriptor["run_id"], cutoff=datetime.fromisoformat(as_of))


def _load_stock(descriptor):
    if descriptor is None:
        return None
    path = Path(descriptor["path"])
    saved = read_pinned(descriptor, max_bytes=STOCK_RECEIPT_BYTES)
    validate_stock_receipt_size(saved)
    handoff = load_handoff_receipt(path.name, artifact_dir=path.parent)
    if saved != handoff:
        raise ValueError("research_stock_receipt_binding_mismatch")
    return handoff


def load_saved_research(entry, ticker):
    source = read_pinned(entry["input"])
    model = read_pinned(entry["accepted"])
    if not isinstance(source, dict) or not isinstance(model, dict):
        raise ValueError("research_publication_document_required")
    if source.get("contract") == canonical.CONTRACT:
        descriptor = entry["stock"]
        handoff = _load_stock(descriptor)
        canonical.validate_publication(source, model, handoff, ticker=ticker,
                                       stock_name=Path(descriptor["path"]).name if descriptor else None,
                                       accepted_sha256=entry["accepted"]["sha256"])
        return source, model, handoff
    view = source["research_view"]
    binding = source["source_binding"]
    properties = source["output_schema"]["properties"]
    if (
        view["ticker"] != ticker or model["ticker"] != ticker or model.get("stage") != "ADJUDICATION"
        or binding["research_view_sha256"] != digest(encoded(view)) or binding["byte_binding_verified"] is not True
        or any(model.get(field) != properties[field]["const"] for field in ("input_digest", "as_of", "NO_SEND"))
        or view["NO_SEND"] is not True or model["NO_SEND"] is not True
    ):
        raise ValueError("research_model_generation_or_subject_mismatch")
    stock_descriptor = entry["stock"]
    handoff = _load_stock(stock_descriptor)
    if "stock_receipt_sha256" in source:
        expected_stock_sha = digest(encoded(handoff)) if handoff else None
        if source["stock_receipt_sha256"] != expected_stock_sha:
            raise ValueError("research_stock_receipt_binding_mismatch")
        args = dict(stock_chart_receipt=handoff, analysis_as_of=model["as_of"]) if handoff else {}
        prompt, schema, _ = build_prompt(view, binding, stage="BLIND", **args)
        if schema != source["output_schema"] or digest(prompt) != source["prompt_sha256"]:
            raise ValueError("research_bound_input_changed")
    elif handoff is None or view["input_provenance"]["technical_source_sha256"] != digest(encoded(handoff["handoff"])):
        raise ValueError("research_stock_receipt_binding_mismatch")
    personal_fields = {"research_context", "holder_context", "holder_adjudication"}
    if personal_fields.intersection(source) or "personal_holder" in model:
        if not personal_fields.issubset(source) or not source["research_context"] or "personal_holder" not in model:
            raise ValueError("research_holder_incomplete_artifact_binding")
        if handoff is None or "stock_receipt_sha256" not in source:
            raise ValueError("research_holder_requires_original_stock_receipt")
        request = dict(source["research_request_scope"], stock_receipt=Path(stock_descriptor["path"]).name,
                       research_personal_context=source["research_context"])
        personal = bound_holder_context(request, handoff)
        if source["holder_context"] != personal:
            raise ValueError("research_holder_calculation_binding_changed")
        adjudication = source["holder_adjudication"]
        blind = adjudication["accepted_blind"]
        prompt, schema, refs = build_prompt(view, binding, stage="ADJUDICATION", prior=blind,
                                           personal_context=personal, **args)
        if (digest(prompt) != adjudication["prompt_sha256"]
                or digest(encoded(schema)) != adjudication["schema_sha256"]
                or validate_output(encoded(model), view=view, binding=binding, stage="ADJUDICATION", catalog=refs,
                                   personal_context=personal, prior=blind) != model):
            raise ValueError("research_holder_original_adjudication_changed")
    return source, model, handoff


def saved_research_market(source):
    if source.get("contract") == canonical.CONTRACT:
        return source["request_scope"]["market"]
    return source["research_view"]["market"]


def saved_research_as_of(model):
    if model.get("contract") == canonical.RESULT_CONTRACT:
        return model["request_scope"]["analysis_as_of"]
    return model["as_of"]


def followup_view(entry, source):
    view = source["research_view"]
    as_of = source["output_schema"]["properties"]["as_of"]["const"]
    capture = None
    error = None
    try:
        capture = load_ratio_capture(entry["capture"], as_of=as_of, ticker=view["ticker"])
    except (FileNotFoundError, OSError, KeyError, ValueError) as exc:
        reason = str(exc).split(":", 1)[0]
        error = reason if re.fullmatch(r"[a-z0-9_]+", reason) else "research_capture_unavailable"
    upgraded, valuation = apply_research_valuation(view, capture)
    if error:
        valuation["capture_status"] = error
    return upgraded, valuation


def _not_ready(ticker, reference, *missing):
    return dict(ticker=ticker, research_reference=reference, status=NOT_READY, missing=list(missing),
                stored_model=dict(research_reference=reference, acceptance_status="UNAVAILABLE"),
                model_executed_during_this_call=False, NO_SEND=True)


def saved_ticker_research(catalog, *, ticker, research_reference):
    ticker = normalize_ticker(ticker)
    entry = lookup_research(catalog, ticker, research_reference)
    if entry is None:
        return _not_ready(ticker, research_reference, "SEALED_RESEARCH_INPUT", "ACCEPTED_MODEL_GENERATION")
    for key in ("input", "accepted", "stock"):
        if key not in entry:
            return _not_ready(ticker, research_reference, "MISSING_" + key.upper())
    try:
        source, model, handoff = load_saved_research(entry, ticker)
    except FileNotFoundError:
        return _not_ready(ticker, research_reference, "PINNED_RESEARCH_ARTIFACT_MISSING")
    except (OSError, KeyError, ValueError, TypeError):
        return _not_ready(ticker, research_reference, "PINNED_RESEARCH_ARTIFACT_REJECTED")

    if source.get("contract") == canonical.CONTRACT:
        if source["request_scope"]["run_id"] != research_reference:
            return _not_ready(ticker, research_reference, "PINNED_RESEARCH_ARTIFACT_REJECTED")
        return canonical.public_readback(entry, source, model, handoff)

    view = source["research_view"]
    chart = stock_chart_reference(handoff, ticker=ticker, market=view["market"], analysis_as_of=model["as_of"]) if handoff else None
    status = view.get("research_valuation_v2") or dict(state="NOT_AVAILABLE_FOR_GENERATION", new_judgment=None, NO_SEND=True)
    if "capture" in entry:
        _, status = followup_view(entry, source)
    if chart:
        chart["evidence_refs"] = [
            {k: item[k] for k in item if k != "data"} for item in handoff["handoff"]["evidence"]
        ]
    context_result = {}
    if context := source.get("holder_context"):
        context_result = dict(research_context=dict(sha256=context["sha256"], state="CONSUMED"),
                              holder_research=dict(model=model["personal_holder"], calculations=context["calculations"],
                                                   scope="USER_SUPPLIED_RESEARCH_ONLY"))
    return dict(
        status="RESEARCH_RESULT_READY", ticker=ticker, research_reference=research_reference,
        analysis_as_of=model["as_of"], original_model=model, original_model_sha256=entry["accepted"]["sha256"],
        input_sha256=entry["input"]["sha256"], financial_observations=view["financial_observations"],
        financial_citations=view["financial_numeric_catalog"], business_evidence=view["business_mechanism"]["source_context"],
        provider_ratios=view["valuation"], research_valuation_v2=status,
        stock=chart, thesis_dated_sr=view["dated_price_structure"], technical_use=dict(
            stock_scores_added=0, independent_overlapping_stock_flow_added=0, stock_bands_as_thesis_sr=False),
        current_price_qualified=False, official_completed_close=None, target_price=None,
        actual_holdings="NOT_ACCESSED", monitoring="NOT_ACCESSED",
        stored_model=dict(research_reference=research_reference, acceptance_status="ACCEPTED", stage=model["stage"]),
        model_executed_during_this_call=False,
        new_model_executed=False,  # Compatibility alias for execution during this read.
        NO_SEND=True,
        missing=["PROVEN_CFO_PERIOD_AND_CAUSE", "FAIR_VALUE_AND_TARGET_PRICE", "OFFICIAL_COMPLETED_CLOSE"],
        **context_result,
    )
