"""Focused checks for the offline review, with no source or writer access."""

from dataclasses import replace
import os
from pathlib import Path

import pytest

from app.services import stock_chart_onboarding_review as review
from app.services.onboarding_readiness_service import OnboardingReadiness, OnboardingRequirement
from app.services.stock_chart_handoff import load_handoff_receipt


@pytest.fixture(scope="module")
def saved_case():
    directory = os.environ.get("TM_PLUGIN_06_RECEIPT_DIR")
    if directory is None:
        pytest.skip("TM_PLUGIN_06_RECEIPT_DIR must point to the accepted local receipt")
    return {
        "receipt_dir": Path(directory),
        "receipt": "KR_086450_2026-11-11_nov11-evening.json",
        "ticker": "086450",
        "market": "KR",
        "analysis_as_of": "2026-11-15T09:46:20+09:00",
    }


@pytest.fixture(scope="module")
def actual_review(saved_case):
    return review.review_saved_candidate(**saved_case)


def test_saved_technical_observations_keep_exact_values_and_dates(saved_case, actual_review):
    handoff = load_handoff_receipt(saved_case["receipt"], artifact_dir=saved_case["receipt_dir"])["handoff"]
    technical = actual_review["technical"]
    reference = technical["reference"]
    assert actual_review["SOURCE_REFERENCE_ACCEPTED"]
    assert technical["status"] == "TECHNICAL_REFERENCE_AVAILABLE"
    assert reference["source"]["bar_as_of_label"] == "2026-11-11"
    assert actual_review["analysis_as_of"] == "2026-11-15T09:46:20+09:00"
    assert reference["observations"]["reference_close"]["value"] == 25700
    assert reference["observations"]["reference_close"]["basis"] == "INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"
    assert reference["current_authority"] is False
    for section in ("instrument", "source", "observations", "code_decision", "quality"):
        assert reference[section] == handoff[section]
    assert reference["evidence_ids"] == [
        f"nov11-evening/086450/{kind}" for kind in ("summary", "structure_facts", "sensitivity", "price_window")
    ]


def test_unavailable_company_evidence_cannot_issue_directions(actual_review):
    assert actual_review["COMPANY_EVIDENCE_AVAILABILITY"] == "COMPANY_EVIDENCE_UNAVAILABLE"
    assert actual_review["company"]["company_evidence_as_of"] is None
    assert actual_review["company"]["issuer_search_status"] == "NOT_EVALUATED"
    assert actual_review["technical"]["reference"]["code_decision"]["grade"] == "B"
    assert actual_review["INVESTMENT_DECISION_STATUS"] == "NOT_ISSUED"
    assert actual_review["integrated_decision"] == {
        "fundamental": "FUNDAMENTAL_INDETERMINATE",
        "entry": "ENTRY_TECHNICAL_REVIEW_ONLY",
        "overall": "OVERALL_NOT_ISSUED",
        "holder": "HOLDER_NOT_ISSUED",
        "decision": None,
        "new_buyer_direction": None,
        "holder_direction": None,
        "confidence": None,
        "fair_price": None,
    }
    assert actual_review["NO_SEND"] and not actual_review["model_executed"]
    assert actual_review["model_calls"] == actual_review["financial_http"] == 0


def test_registration_review_separates_candidate_intent_and_operating_state(actual_review):
    registration = actual_review["registration"]
    assert registration["research_candidate"] == "CAN_REVIEW_AS_RESEARCH_CANDIDATE"
    assert registration["application_review"] == "REGISTRATION_PENDING_PREREQUISITES"
    assert registration["prerequisites"]["SECURITY_MASTER"]["receipt_identity_status"] == "IDENTITY_PENDING"
    assert registration["first_unmet_registration_gate"]["field"] == "registration_requested_at"
    identity = registration["registered_identity_discovery"]
    assert identity["eligible"] is False
    assert registration["first_unmet_registration_gate"]["denial"] in identity["denials"]
    assert registration["registered_source_intake"]["eligible"] is False
    assert registration["monitoring_active"]["operating_state"] == "NOT_EVALUATED"
    assert registration["production_eligible"]["operating_state"] == "NOT_EVALUATED"
    assert not actual_review["REGISTRATION_APPLIED"] and not actual_review["ACTIVE_CHANGED"]


def test_market_cutoff_rejects_a_later_chart(saved_case):
    with pytest.raises(ValueError, match="company_reference_after_analysis"):
        review.review_saved_candidate(**(saved_case | {"analysis_as_of": "2026-11-10T09:46:20+09:00"}))


def test_test_only_validated_company_input_does_not_issue_decisions_or_activate(monkeypatch):
    # TEST_ONLY: stub the dated builder at its input-validation boundary with a fictitious subject.
    chart = {
        "instrument": {"symbol": "TESTONLY", "name": "TEST_ONLY", "exchange": "NASDAQ"},
        "identity": {"status": "TEST_ONLY"},
    }
    prepared = {
        "ticker": "TESTONLY", "market": "us", "receipt": "test-only", "handoff_sha256": "test-only",
        "analysis_as_of": "2026-11-15T00:00:00+00:00", "state": "COMPANY_RESEARCH_INPUT_READY",
        "company_evidence_as_of": "2026-11-10T00:00:00+00:00", "external_technical_reference": chart,
        "NO_SEND": True, "Strict_NATIVE_STAGE_READY": False, "model_executed": False, "decision": None,
    }
    monkeypatch.setattr(review, "load_handoff_receipt", lambda *args, **kwargs: {})
    monkeypatch.setattr(review, "prepare_from_receipt", lambda *args, **kwargs: prepared)
    result = review.review_saved_candidate(receipt_dir=None, receipt="test-only", ticker="TESTONLY",
                                           market="US", analysis_as_of=prepared["analysis_as_of"])
    assert result["company"]["company_intake_status"] == "INPUT_VALIDATED"
    assert result["integrated_decision"]["fundamental"] == "FUNDAMENTAL_INPUT_ONLY"
    assert result["integrated_decision"]["decision"] is None
    assert result["REGISTRATION_ELIGIBILITY_STATUS"] == "REGISTRATION_PENDING_PREREQUISITES"
    assert not result["model_executed"] and not result["ACTIVE_CHANGED"]


def test_test_only_monitoring_readiness_can_differ_from_full_onboarding():
    # TEST_ONLY: the existing monitoring exception requires independent prerequisites.
    decision = OnboardingRequirement.DECISION_READINESS
    readiness = OnboardingReadiness(
        contract="monitoring-onboarding-readiness-v1", ticker="TESTONLY", market="us",
        onboarding_ready=False, blocking_requirements=(decision,), safe_unavailable_requirements=(),
        completed_requirements=(), failure_stage=decision, as_of="2026-11-15T00:00:00+00:00",
        requirement_details={decision: {"independent_monitoring_prerequisites_verified": True}},
    )
    assert readiness.monitoring_ready
    assert not readiness.onboarding_ready
    assert not replace(readiness, requirement_details={}).monitoring_ready
