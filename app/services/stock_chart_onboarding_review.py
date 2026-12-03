"""No-write review of one candidate with a preserved Stock Chart reference."""

from datetime import datetime

from app.models.watchlist import WatchlistItem
from app.services.onboarding_readiness_service import (
    OnboardingRequirement,
    OnboardingState,
    evaluate_identity_discovery,
    evaluate_source_intake,
)
from app.services.stock_chart_company_research import prepare_from_receipt
from app.services.stock_chart_handoff import load_handoff_receipt
from app.services.unified_source_policy import UnifiedSourcePolicy


def _registration_review(chart, cutoff):
    instrument = chart["instrument"]
    # The receipt is a research reference. No registered rows or execution request
    # were supplied to this review. Do not derive registered identity from the chart.
    candidate = WatchlistItem(
        ticker=instrument["symbol"],
        company_name=instrument["name"] or "",
        exchange=None,
        monitoring_requested=False,
        registration_requested_at=None,
        active=False,
        onboarding_state=OnboardingState.PENDING_ONBOARDING,
        production_eligible=False,
    )
    policy = UnifiedSourcePolicy(frozenset())
    discovery = evaluate_identity_discovery(
        candidate, None, None, None, cutoff=cutoff, policy=policy,
    )
    intake = evaluate_source_intake(candidate, None, None, None, cutoff=cutoff, policy=policy)
    return {
        "mode": "REGISTRATION_DECISION_OFFLINE_ONLY",
        "request_scope": "ELIGIBILITY_REVIEW_ONLY",
        "research_candidate": "CAN_REVIEW_AS_RESEARCH_CANDIDATE",
        "application_review": "REGISTRATION_PENDING_PREREQUISITES",
        "first_unmet_registration_gate": {
            "service": "evaluate_identity_discovery",
            "denial": "identity_discovery_current_registration_intent_required",
            "field": "registration_requested_at",
        },
        "prerequisites": {
            "explicit_registration_request": "NOT_PROVIDED",
            OnboardingRequirement.IDENTITY.value: {
                "ticker_from_receipt": instrument["symbol"],
                "exchange_from_receipt": instrument["exchange"],
                "official_exchange_verified": False,
            },
            OnboardingRequirement.SECURITY_MASTER.value: {
                "receipt_identity_status": chart["identity"]["status"],
                "independent_official_security_or_issuer_record": "NOT_PROVIDED",
            },
            OnboardingRequirement.COMPANY_PROFILE.value: "NOT_PROVIDED_AS_REGISTRATION_EVIDENCE",
            OnboardingRequirement.INVESTMENT_LOGIC.value: "USER_MONITORING_THESIS_NOT_PROVIDED",
            OnboardingRequirement.INITIAL_EVIDENCE.value: "ONBOARDING_EVIDENCE_NOT_ADMITTED",
            OnboardingRequirement.INITIAL_BASELINE_ASSESSMENT.value: "NOT_PREPARED",
        },
        "registered_identity_discovery": {
            "eligible": discovery["identity_discovery_eligible"], "denials": discovery["denials"],
        },
        "registered_source_intake": {
            "eligible": intake["registered_source_intake_eligible"], "denials": intake["denials"],
        },
        "monitoring_active": {"operating_state": "NOT_EVALUATED", "activation_performed": False},
        "decision_readiness": {"status": "NOT_ISSUED", "accepted_decision": None},
        "production_eligible": {"operating_state": "NOT_EVALUATED", "delivery_authorized": False},
    }


def review_saved_candidate(*, receipt_dir, receipt, ticker, market, analysis_as_of,
                           archive=None, archive_sha=None):
    record = load_handoff_receipt(receipt, artifact_dir=receipt_dir)
    prepared = prepare_from_receipt(
        record, receipt=receipt, ticker=ticker, market=market, analysis_as_of=analysis_as_of,
        archive=archive, archive_sha=archive_sha, allow_unavailable_subject=True,
    )
    chart = prepared["external_technical_reference"]
    company_status = prepared["state"]
    company_ready = company_status == "COMPANY_RESEARCH_INPUT_READY"
    registration = _registration_review(chart, datetime.fromisoformat(analysis_as_of))
    return {
        "ticker": prepared["ticker"],
        "market": prepared["market"],
        "receipt": prepared["receipt"],
        "handoff_sha256": prepared["handoff_sha256"],
        "analysis_as_of": prepared["analysis_as_of"],
        "SOURCE_REFERENCE_ACCEPTED": True,
        "COMPANY_EVIDENCE_AVAILABILITY": company_status,
        "INVESTMENT_DECISION_STATUS": "NOT_ISSUED",
        "REGISTRATION_ELIGIBILITY_STATUS": registration["application_review"],
        "REGISTRATION_APPLIED": False,
        "ACTIVE_CHANGED": False,
        "NO_SEND": prepared["NO_SEND"],
        "Strict_NATIVE_STAGE_READY": prepared["Strict_NATIVE_STAGE_READY"],
        "model_executed": prepared["model_executed"],
        "model_calls": 0,
        "financial_http": 0,
        "technical": {"status": "TECHNICAL_REFERENCE_AVAILABLE", "reference": chart},
        "company": {
            "fundamental_status": "DATED_INPUT_AVAILABLE" if company_ready else "UNAVAILABLE",
            "company_evidence_as_of": prepared["company_evidence_as_of"],
            "company_intake_status": "INPUT_VALIDATED" if company_ready else "NOT_EVALUATED",
            "issuer_search_status": "NOT_EVALUATED",
            "missing_evidence": [] if company_ready else [
                "OFFICIAL_COMPANY_PROFILE", "DATED_REPORTED_FINANCIALS", "DATED_VALUATION_WITH_BASIS",
            ],
        },
        "integrated_decision": {
            "fundamental": "FUNDAMENTAL_INPUT_ONLY" if company_ready else "FUNDAMENTAL_INDETERMINATE",
            "entry": "ENTRY_TECHNICAL_REVIEW_ONLY",
            "overall": "OVERALL_NOT_ISSUED",
            "holder": "HOLDER_NOT_ISSUED",
            "decision": prepared["decision"],
            "new_buyer_direction": None,
            "holder_direction": None,
            "confidence": None,
            "fair_price": None,
        },
        "registration": registration,
    }
