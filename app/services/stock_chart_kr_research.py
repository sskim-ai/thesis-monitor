"""Bridge original OpenDART captures to the dated Stock Chart research input."""

from datetime import datetime
import json
import re

from app.providers.opendart_corp_codes import _parse_corp_code_zip
from app.services.bounded_financial_acquisition import make_plan
from app.services.bounded_financial_projection import project
from app.services.bounded_financial_stock_owner import reported_comparisons
from app.services.company_profile_service import OpenDartCompanyProfileSource
from app.services.dated_economic_research import consume_research
from app.services.dated_research_model import build_prompt, digest, encoded, stock_chart_reference
from app.services.market_session import SEOUL
from app.services.public_capture_storage import FileCaptureArchive
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.vnext_research_store import plain

_EXCHANGES = {"Y": "KOSPI", "K": "KOSDAQ"}
_DART_HOST = "opendart.fss.or.kr"


def _timestamp(value):
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("aware_source_or_analysis_cutoff_required")
    return instant


def _identity_capture(archive, run_id, endpoint, query, cutoff):
    request = dict(host=_DART_HOST, path=endpoint, method="GET", api="", query=query, body="", page="")
    located = archive.find_capture(run_id, "OpenDART", digest(encoded(request)))
    if located is None:
        raise ValueError("opendart_official_identity_capture_missing:" + endpoint)
    path, receipt_json = located
    receipt = json.loads(receipt_json)
    captured = _timestamp(receipt["captured_at"])
    if (receipt["request"] != request or receipt["raw_birth"] != "CURRENT_HTTP"
            or receipt["provider"] != "OpenDART" or receipt["run_id"] != run_id
            or receipt["status"] != 200 or receipt["auth"] is not False
            or not _timestamp(archive.run_started_at(run_id)) <= _timestamp(receipt["started_at"]) <= captured <= cutoff):
        raise ValueError("opendart_identity_capture_scope_or_cutoff")
    return plain(path).read_bytes(), receipt


def plan_kr_company_source(*, ticker, run_id, identity_root, identity_manifest_sha, identity_seal_sha,
                           filing_cutoff, analysis_as_of, policy):
    """Resolve the exact issuer from the sealed original and compile the existing bounded plan."""
    policy.require("opendart")
    cutoff = _timestamp(analysis_as_of)
    filing_time = _timestamp(filing_cutoff).astimezone(SEOUL)
    if not re.fullmatch(r"[0-9]{6}", ticker) or filing_time > cutoff:
        raise ValueError("kr_research_ticker_or_filing_cutoff")
    archive = FileCaptureArchive.open_sealed_read_only(
        identity_root, expected_manifest_sha256=identity_manifest_sha,
        expected_capture_seal_sha256=identity_seal_sha,
    )
    if [identity["ticker"] for identity in archive.identities()] != [ticker]:
        raise ValueError("kr_research_identity_archive_subject_mismatch")
    raw, map_receipt = _identity_capture(archive, run_id, "/api/corpCode.xml", {}, cutoff)
    matches = [item for item in _parse_corp_code_zip(raw) if item.stock_code == ticker]
    if len(matches) != 1 or not re.fullmatch(r"[0-9]{8}", matches[0].corp_code):
        raise ValueError("opendart_exact_listing_issuer_required")
    company = matches[0]
    raw, profile_receipt = _identity_capture(archive, run_id, "/api/company.json",
                                             {"corp_code": company.corp_code}, cutoff)
    payload = json.loads(raw)
    exchange = _EXCHANGES.get(payload.get("corp_cls"))
    legal_name = str(payload.get("corp_name") or "").strip()
    if (payload.get("status") != "000" or payload.get("stock_code") != ticker
            or payload.get("corp_code") != company.corp_code or not legal_name or not exchange):
        raise ValueError("opendart_profile_listing_or_issuer_mismatch")
    profile = OpenDartCompanyProfileSource.project_profile(company, payload, ticker=ticker, company_name=legal_name)
    # These identifiers scope the bounded reader to the official source. No SecurityMaster row is created.
    security = dict(ticker=ticker, country="KR", exchange=exchange, company_name=legal_name,
                    canonical_company_id="DART:" + company.corp_code,
                    canonical_security_id=f"{exchange}:{ticker}", identity_provider="opendart_company",
                    corp_code=company.corp_code)
    plan = make_plan(security, market="kr", cutoff=filing_time, run_id=run_id,
                     maximum_retries_per_request=0)
    return plan, {
        "security": security, "profile": profile, "corp_code_receipt": map_receipt, "profile_receipt": profile_receipt,
        "fiscal_year_end_month": str(payload.get("acc_mt") or "").strip().zfill(2),
        "scope": "OFFICIAL_DART_LISTING_AND_INDUSTRY_AT_CAPTURE",
    }


def prepare_kr_company_research(*, receipt_dir, receipt, financial_dir, **subject):
    """Reopen original bounded captures and prepare BLIND input without dispatching a model."""
    plan, issuer = plan_kr_company_source(**subject)
    if issuer["fiscal_year_end_month"] != "12":
        raise ValueError("opendart_calendar_year_financial_period_unproven")
    cutoff = _timestamp(subject["analysis_as_of"])
    record = load_handoff_receipt(receipt, artifact_dir=receipt_dir)
    chart = stock_chart_reference(record, ticker=plan["ticker"], market="KR", analysis_as_of=subject["analysis_as_of"])
    if chart["instrument"]["exchange"] not in (None, "KRX", issuer["security"]["exchange"]):
        raise ValueError("stock_chart_official_listing_conflict")
    directory = plain(financial_dir)
    acquisition = json.loads(plain(directory / "acquisition.json").read_bytes())
    receipts = [json.loads(plain(path).read_bytes()) for path in sorted(directory.glob("request-*-attempt-*.receipt.json"))]
    for row in receipts:
        stamp = _timestamp(row["finished_at"])
        if (not _timestamp(issuer["profile_receipt"]["captured_at"]) <= _timestamp(row["started_at"]) <= stamp <= cutoff
                or row["attempt"] != 1 or row["failure_class"] is not None
                or row["HTTP_status"] != 200 or row["provider_status"] not in {"000", "013"}):
            raise ValueError("opendart_statement_capture_scope_or_cutoff")
    projection = project(plan, acquisition, directory, receipts, field_semantics=True)
    facts, denied = reported_comparisons(plan, projection)
    captured_by_hash = {row["raw_sha256"]: row["finished_at"] for row in receipts}
    fields = [dict(row, capture_as_of=captured_by_hash[row["raw_artifact_sha256"]])
              for row in projection["fields"] if row["context_eligible"]]
    evidence = []
    for fact in facts:
        cell = fact["fields"]
        matches = [row for row in fields if row["source_document_id"] == cell["source_receipt"]
                   and row["occurrence_id"] == cell["source_occurrences"][0]]
        if len(matches) != 1:
            raise ValueError("opendart_comparison_receipt_not_unique")
        raw = matches[0]
        evidence.append(dict(ref=fact["fact_id"], field="financial." + cell["metric"], status="SOURCE_REFERENCE",
                             source_sha=raw["raw_artifact_sha256"], lineage_group=fact["quality_receipt_sha256"],
                             data=dict(fields=dict(cell, source_cutoff=plan["cutoff"],
                                                   capture_as_of=raw["capture_as_of"]),
                                       interpretation_eligible=fact["interpretation_eligible"])))
    profile_receipt = issuer["profile_receipt"]
    profile = issuer["profile"]
    context = [] if profile is None else [dict(
        ticker=plan["ticker"], category="business_context", source_ref="opendart-profile:" + profile_receipt["raw_sha256"],
        source_sha256=profile_receipt["raw_sha256"], as_of=profile_receipt["captured_at"],
        content=dict(name=profile.legal_name, industry_code=profile.official_industry_code),
        interpretation="OFFICIAL_INDUSTRY_PROFILE_ONLY_PRODUCT_MIX_AND_CAUSE_UNESTABLISHED",
    )]
    as_of = max((profile_receipt["captured_at"], *captured_by_hash.values()), key=_timestamp)
    packet = dict(contract="C22C_EXISTING_SOURCE_DATED_INVESTMENT_INPUT", ticker=plan["ticker"],
                  economic=dict(evidence=evidence, as_of=as_of, original_source_sha256=digest(encoded(projection))),
                  technical={"evidence": []}, technical_source_sha256=digest(encoded(record["handoff"])))
    view = consume_research(packet, input_sha256=digest(encoded(packet)), public_context=context,
                            stock_chart_reference=chart)
    result = dict(
        security=issuer["security"], official_profile=context, financial_fields=fields,
        financial_denials=projection["denials"] + denied, valuation=[],
        technical_reference=chart, research_view=view, model_input=None,
        technical_use={
            "scope": "DATED_TECHNICAL_REFERENCE_ONLY",
            "used_for": ["dated_structure", "conditional_entry_context", "counter_evidence"],
            "stock_scores_added": False, "stock_flow_counted_as_independent": False,
            "stock_band_as_thesis_support_resistance": False,
            "thesis_owned_technical_refs": [],
        },
        NO_SEND=True, model_executed=False, Strict_NATIVE_STAGE_READY=False,
    )
    if view["ECONOMIC_REASONING_INPUT_READY"]:
        binding = dict(byte_binding_verified=True, research_view_sha256=digest(encoded(view)),
                       original_sha256=digest(encoded(packet)), identity_capture_seal_sha256=subject["identity_seal_sha"])
        prompt, schema, _catalog = build_prompt(view, binding, stage="BLIND", stock_chart_receipt=record,
                                                analysis_as_of=subject["analysis_as_of"])
        result.update(source_binding=binding, model_input=dict(prompt=prompt.decode(), output_schema=schema))
    return result
