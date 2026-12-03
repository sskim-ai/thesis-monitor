"""Research context intake and durable request identity, with an offline planner fixture."""

from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from app.services import research_jobs
from app.services.dated_research_model import digest, encoded
from app.services.research_personal_context import CONTEXT_MAX_BYTES, parse_personal_context
from app.services.stock_chart_handoff import accept_handoff
from app.services.unified_run_artifacts import durable_json
from scripts import on_demand_research_execution
from test_stock_chart_handoff import payload as stock_handoff_payload  # noqa: F401


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 3, 7, tzinfo=timezone.utc).astimezone(tz)


@pytest.fixture
def research(tmp_path, stock_handoff_payload, monkeypatch):
    intake = tmp_path / "intake"
    intake.mkdir(mode=0o700)
    receipt = accept_handoff(stock_handoff_payload, artifact_dir=intake)["artifact"]
    catalog = tmp_path / "catalog.json"
    durable_json(catalog, {"research": {}}, exclusive=True)
    pin = dict(path=str(catalog), sha256=digest(catalog.read_bytes()))
    jobs = research_jobs.ResearchJobs(tmp_path / "jobs", base_catalog=pin, policy={"model_binary": "fixture"},
                                    receipt_dir=intake, archive={"fixture": True})
    calls = []

    def compile_offline(request, *, output):
        calls.append(deepcopy(request))
        return dict(analysis_as_of=request["analysis_as_of"], model_stages=["BLIND", "ADJUDICATION"],
                    maximum_provider_physical_http={}, model_profile="fixture", model_internal_usage="fixture",
                    live_sources=[], identity_collection_in_this_run=False, approval_requires_official_identity=False)

    monkeypatch.setattr(research_jobs, "datetime", FixedClock)
    monkeypatch.setattr(research_jobs, "prepare_research_request", lambda **subject: {
        "ticker": subject["ticker"], "model_input": {"fixture": True},
        "sources": {axis: {"status": "AVAILABLE"} for axis in ("financials", "business", "valuation", "ohlcv", "thesis_sr")},
    })
    # Real bounded local storage and real V1 identity/binding; no acquisition, model execution or Catalog publication.
    monkeypatch.setattr(on_demand_research_execution, "compile_plan", compile_offline)
    subject = dict(ticker="ZZFIX", market="US", exchange="NASDAQ", request_id="context-request",
                   stock_receipt_reference=receipt)
    evidence_id = stock_handoff_payload["evidence"][0]["evidence_id"]
    context = {
        "version": "TM_RESEARCH_CONTEXT_V1", "analysis_as_of": "2026-12-03T08:00:00+00:00",
        "instrument": {"ticker": "ZZFIX", "market": "US", "exchange": "NASDAQ", "currency": "USD",
                       "share_basis": "TRADED_SECURITY"},
        "stock": {"receipt_reference": receipt, "handoff_sha256": digest(encoded(stock_handoff_payload)),
                  "evidence_ids": [evidence_id]},
        "user_inputs": {"quantity": {"status": "EXAMPLE", "value": "25.0"},
                        "available_cash": {"status": "UNKNOWN", "value": None}},
        "independent_analysis": {"actor": "Stock Chart Analysis", "version": "1.0.8", "summary": "PRIVATE-MARKER",
                                 "positive_evidence": [], "counter_evidence": [{"summary": "기술 약화", "evidence_ids": [evidence_id]}]},
        "current_choices": [{"action": "HOLD", "reason": "가격 확인"}],
        "future_scenarios": [{"action": "ADD", "condition": "지지 회복", "unfilled": "노출 유지",
                              "failed_before_fill": "지지 재확인", "assumed_price": "50", "assumed_quantity": "2"}],
    }
    return jobs, subject, context, intake / receipt, calls


def test_context_canonical_retry_preserves_first_raw_and_scope(research):
    jobs, subject, context, receipt, calls = research
    original = receipt.read_bytes()
    raw = json.dumps(context, ensure_ascii=False, indent=2) + "\n"
    planned = jobs.request(subject | dict(context_json=raw))
    assert planned["status"] == "APPROVAL_REQUIRED" and planned["model_executed"] is False
    assert planned["research_context"]["state"] == "BOUND"
    assert planned["analysis_as_of"] == "2026-12-03T08:00:00+00:00"
    assert "PRIVATE-MARKER" not in json.dumps(planned)
    initial_record = jobs.request_record(subject["request_id"])
    assert initial_record["personal_context"]["raw_json"] == raw
    assert initial_record["personal_context"]["raw_sha256"] == digest(raw.encode())
    stored = jobs.requests / (subject["request_id"] + ".json")
    initial_bytes = stored.read_bytes()
    replay = deepcopy(context)
    replay["analysis_as_of"] = "2026-12-03T17:00:00+09:00"
    replay["user_inputs"]["quantity"]["value"] = "25"
    assert jobs.request(subject | dict(context_json=json.dumps(replay, sort_keys=True),
                                       intent="EXECUTE_APPROVED", analysis_as_of=replay["analysis_as_of"])) == planned
    assert receipt.read_bytes() == original and stored.read_bytes() == initial_bytes
    assert len(calls) == 1
    assert calls[0]["research_personal_context"]["sha256"] == planned["research_context"]["sha256"]
    assert calls[0]["research_personal_context"]["payload"]["user_inputs"]["available_cash"]["value"] is None
    assert not list(jobs.states.iterdir())
    replay["user_inputs"]["quantity"]["value"] = "26"
    assert jobs.request(subject | dict(context_json=json.dumps(replay)))["status"] == "REQUEST_CONFLICT"
    assert jobs.request(subject)["status"] == "REQUEST_CONFLICT"
    assert jobs.request(subject | dict(context_json=raw, analysis_as_of="2026-12-03T07:59:00+00:00"))[
        "status"] == "REQUEST_CONFLICT"
    assert jobs.request(subject | dict(context_json=raw, stock_receipt_reference="other.json"))[
        "status"] == "REQUEST_CONFLICT"


def test_queue_status_respects_admission_cutoff_before_running_deadline(research, monkeypatch):
    jobs, subject, context, _, calls = research
    planned = jobs.request(subject | dict(context_json=json.dumps(context)))
    assert planned['status'] == 'APPROVAL_REQUIRED'
    record = jobs.request_record(subject['request_id'])
    jobs.state(record, 'QUEUED')

    class AfterAdmissionCutoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, 8, 1, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(research_jobs, 'datetime', AfterAdmissionCutoff)
    rejected = jobs.status(subject)
    assert rejected['status'] == 'FAILED' and rejected['missing'] == ['EXECUTION_WINDOW_EXPIRED']
    assert jobs.read_state(record)['status'] == 'QUEUED'
    jobs.state(record, 'RUNNING')
    assert jobs.status(subject)['status'] == 'RUNNING'
    assert len(calls) == 1


@pytest.mark.parametrize("wrong,error", [
    ("receipt", "research_context_receipt_mismatch"), ("currency", "research_context_receipt_mismatch"),
    ("evidence", "research_context_evidence_mismatch"), ("as_of", "research_context_scope_mismatch"),
    ("subject", "research_context_scope_mismatch"), ("no_receipt", "research_context_receipt_required"),
])
def test_scope_validation_rejects_mixed_custody_before_storage(research, wrong, error):
    jobs, subject, context, _, calls = research
    if wrong == "receipt":
        context["stock"]["handoff_sha256"] = "a" * 64
    elif wrong == "currency":
        context["instrument"]["currency"] = "KRW"
    elif wrong == "evidence":
        context["independent_analysis"]["counter_evidence"] = []
        context["stock"]["evidence_ids"] = ["not-retained"]
    elif wrong == "as_of":
        subject["analysis_as_of"] = "2026-12-03T07:59:00+00:00"
    elif wrong == "subject":
        context["instrument"]["ticker"] = "OTHER"
    else:
        subject.pop("stock_receipt_reference")
    with pytest.raises(ValueError, match=f"^{error}$"):
        jobs.request(subject | dict(context_json=json.dumps(context)))
    assert not calls and not list(jobs.requests.iterdir())


def test_shape_bounds_and_unknown_reject_without_secret_echo(research):
    _, _, context, _, _ = research
    context["user_inputs"]["available_cash"]["value"] = "0"
    for incoming in (json.dumps(context), '{"version":"PRIVATE-MARKER","version":"different"}', '["PRIVATE-MARKER"]'):
        with pytest.raises(ValueError, match="^invalid_research_context$"):
            parse_personal_context(incoming)
    with pytest.raises(ValueError, match="^research_context_too_large$"):
        parse_personal_context("가" * (CONTEXT_MAX_BYTES // 2))


def test_old_request_no_context_and_public_consumption_requires_matching_result(research, monkeypatch):
    jobs, subject, context, _, calls = research
    old_subject = subject | dict(request_id="legacy-request")
    old = jobs.request(old_subject)
    assert "research_context" not in old and "personal_context" not in jobs.request_record("legacy-request")
    assert jobs.request(old_subject | dict(intent="EXECUTE_APPROVED",
                                           analysis_as_of=old["approval_plan"]["analysis_as_of"])) == old
    planned = jobs.request(subject | dict(context_json=json.dumps(context)))
    record = jobs.request_record(subject["request_id"])
    jobs.state(record, "RUNNING", queue_approval={"private": "do-not-leak"})
    pending = jobs.status(subject)
    assert "queue_approval" not in pending and pending["research_context"]["state"] == "BOUND"
    assert "model_executed" not in pending
    jobs.state(record, "READY")
    monkeypatch.setattr(research_jobs, "saved_ticker_research", lambda *a, **k: {"status": "RESEARCH_RESULT_READY"})
    assert jobs.status(subject)["missing"] == ["SEALED_RESEARCH_CONTEXT"]
    monkeypatch.setattr(research_jobs, "saved_ticker_research", lambda *a, **k: dict(status="RESEARCH_RESULT_READY",
          research_context={"sha256": planned["research_context"]["sha256"], "state": "CONSUMED"}))
    accepted = jobs.status(subject)
    assert accepted["model_executed"] and accepted["research_context"]["state"] == "CONSUMED"
    assert "PRIVATE-MARKER" not in json.dumps(accepted)
    assert len(calls) == 2


def test_modified_private_context_envelope_cannot_be_reused(research):
    jobs, subject, context, _, _ = research
    jobs.request(subject | dict(context_json=json.dumps(context)))
    record = jobs.request_record(subject["request_id"])
    record["execution"]["research_personal_context"]["payload"]["independent_analysis"]["summary"] = "Changed"
    durable_json(jobs.requests / (subject["request_id"] + ".json"), record)
    with pytest.raises(ValueError, match="^research_context_binding_changed$"):
        jobs.status(subject)
