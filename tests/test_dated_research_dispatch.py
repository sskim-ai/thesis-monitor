import json
import subprocess
import sys

import pytest

from app.services.dated_research_model import AXES, build_prompt, digest, encoded
from app.services.stock_chart_handoff import accept_handoff
from scripts.dated_research_dispatch import main, prepare_input, public_usage, run_stages
from test_stock_chart_handoff import payload


@pytest.fixture
def sealed_research(tmp_path, payload):
    receipt_dir = tmp_path / "receipts"
    received = accept_handoff(payload, artifact_dir=receipt_dir)
    record = json.loads((receipt_dir / received["artifact"]).read_bytes())
    cutoff = "2026-11-15T10:53:05.444189+09:00"
    fiscal = "2026-06-30"
    amounts = {"revenue": 120, "operating_income": 15}
    view = dict(
        ticker="ZZFIX", market="US", as_of=cutoff, NO_SEND=True,
        STRICT_NATIVE_STAGE_READY=False, ECONOMIC_REASONING_INPUT_READY=True,
        technical=dict(evidence=[], coverage="DATED_TECHNICAL_REFERENCE_ONLY"),
        business_mechanism=dict(source_context=[]), verified_mechanism_count=0,
        dated_price_structure=None, valuation=[], market_expectations=dict(source_evidence=[]),
        structural_risk=dict(occurred_risk_assertion=None),
        financial_observations=[dict(
            role="QUANTITATIVE_COMPARISON", original_ref="economic-filing", original_fields=amounts,
            source_sha="a" * 64, original_quality={}, lineage_group="fixture", source_cutoff=cutoff,
        )],
        financial_numeric_catalog=[
            dict(ref="economic-filing", path=k, value=v, unit="USD", as_of=fiscal, basis="SINGLE_QUARTER")
            for k, v in amounts.items()
        ],
    )
    binding = dict(byte_binding_verified=True, research_view_sha256=digest(encoded(view)))
    prompt, schema, _ = build_prompt(view, binding, stage="BLIND", stock_chart_receipt=record,
                                     analysis_as_of=cutoff)
    raw = encoded(dict(research_view=view, source_binding=binding, prompt=prompt.decode(), output_schema=schema))
    source = tmp_path / "sealed.json"
    source.write_bytes(raw)
    args = dict(source_sha256=digest(raw), prompt_sha256=digest(prompt), receipt_dir=receipt_dir,
                receipt_name=received["artifact"], ticker="ZZFIX", as_of=cutoff)
    return source, args


def output_for(prompt, schema):
    request = json.loads(prompt.split(b"BOUND_RESEARCH_INPUT:\n", 1)[1])
    fields = schema["properties"]
    row = {key: fields[key]["const"] for key in ("ticker", "input_digest", "as_of", "NO_SEND",
                                                "Strict_NATIVE_STAGE_READY")}
    states = ("CONDITIONAL", "WAIT", "REVIEW", "HYPOTHESIS", "UNKNOWN",
              "POTENTIAL_EXPOSURE", "UNKNOWN", "UNKNOWN")
    row.update({axis: dict(state=state, confidence="LOW", statement="Fixture",
                           refs=["economic-filing"]) for axis, state in zip(AXES, states, strict=True)})
    row.update(stage=request["stage"], thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS",
               what_changes_mind=["Filing"], uncertainty=["Valuation missing"],
               adjudication_change_reason="NOT_APPLICABLE_BLIND" if request["stage"] == "BLIND" else "Retained",
               citations=[dict(axis="overall", **fact) for fact in request["reference_catalog"]["numeric_facts"]])
    return request, row


def test_exact_input_binding_rejects_a_different_blind_prompt(sealed_research):
    source, args = sealed_research
    assert prepare_input(source, **args).schema["properties"]["ticker"]["const"] == "ZZFIX"
    with pytest.raises(ValueError, match="sealed_blind_input_or_schema_mismatch"):
        prepare_input(source, **(args | {"prompt_sha256": "0" * 64}))
    source.write_bytes(source.read_bytes() + b" ")
    with pytest.raises(ValueError, match="research_input_file_sha_mismatch"):
        prepare_input(source, **args)


def test_adj_sees_only_original_validator_accepted_blind(tmp_path, sealed_research):
    source, args = sealed_research
    prepared = prepare_input(source, **args)
    requests, responses = [], []

    def invoke(_, binary, prompt, schema, receipt):
        request, response = output_for(prompt, schema)
        requests.append(request)
        responses.append(response)
        receipt["wrapper_invocations"] = 1
        return encoded(response)

    destination = tmp_path / "result"
    result = run_stages(prepared, destination=destination, binary=None, invoke=invoke)
    assert requests[0]["accepted_blind"] is None
    assert requests[1]["accepted_blind"] == responses[0]
    assert requests[0]["reference_catalog"] == requests[1]["reference_catalog"]
    assert result["model_accepted"] is True
    assert result["model_accepted_stages"] == ["BLIND", "ADJUDICATION"]
    assert (destination / "ADJUDICATION" / "NO-SEND.md").is_file()
    with pytest.raises(FileExistsError):
        run_stages(prepared, destination=destination, binary=None, invoke=invoke)
    assert len(requests) == 2


def test_original_citation_rejection_stops_before_adj(tmp_path, sealed_research):
    source, args = sealed_research
    prepared = prepare_input(source, **args)

    def invoke(_, binary, prompt, schema, receipt):
        _, response = output_for(prompt, schema)
        response["citations"][0]["value"] += 1
        receipt["wrapper_invocations"] = 1
        return encoded(response)

    result = run_stages(prepared, destination=tmp_path / "result", binary=None, invoke=invoke)
    assert result["model_executed"] is True
    assert result["model_accepted"] is False
    assert result["model_accepted_stages"] == []
    assert [r.get("failure") for r in result["stages"]] == ["numeric_value_unit_period_basis_mismatch"]
    assert not (tmp_path / "result" / "ADJUDICATION").exists()


def test_adj_timeout_preserves_blind_and_does_not_retry(tmp_path, sealed_research):
    source, args = sealed_research
    prepared = prepare_input(source, **args)
    attempted = []

    def invoke(_, binary, prompt, schema, receipt):
        request, response = output_for(prompt, schema)
        attempted.append(request["stage"])
        receipt["wrapper_invocations"] = 1
        if request["stage"] == "ADJUDICATION":
            raise subprocess.TimeoutExpired("fixture", 600)
        return encoded(response)

    result = run_stages(prepared, destination=tmp_path / "result", binary=None, invoke=invoke)
    assert attempted == ["BLIND", "ADJUDICATION"]
    assert result["model_accepted_stages"] == ["BLIND"]
    assert result["stages"][1]["failure"] == "native_CLI_timeout_no_retry"


def test_execution_requires_explicit_native_cost_acceptance(tmp_path, monkeypatch):
    binary = tmp_path / "fixture-cli"
    binary.write_bytes(b"fixture")
    binary.chmod(0o700)
    destination = tmp_path / "result"
    monkeypatch.setattr(sys, "argv", [
        "dated_research_dispatch", "--source", str(tmp_path / "missing"), "--source-sha256", "unused",
        "--prompt-sha256", "unused", "--receipt-dir", str(tmp_path), "--receipt-name", "unused",
        "--ticker", "ZZFIX", "--as-of", "unused", "--binary", str(binary), "--binary-sha256",
        digest(binary.read_bytes()), "--out", str(destination), "--execute-approved",
    ])
    with pytest.raises(ValueError, match="explicit_approval_of_native_cost_uncertainty_required"):
        main()
    assert not destination.exists()


def test_public_usage_filters_counts_and_rejects_tool_activity(tmp_path):
    sample = tmp_path / "events.jsonl"
    events = [{"type": "turn.started"}, {"type": "item.completed", "item": {"type": "agent_message"}},
              {"type": "turn.completed", "usage": {"input_tokens": 80, "output_tokens": 42, "credits": 8}}]
    sample.write_bytes(b"\n".join(map(encoded, events)))
    assert public_usage(sample) == [{"input_tokens": 80, "output_tokens": 42}]
    events[1]["item"]["type"] = "mcp_tool_call"
    sample.write_bytes(b"\n".join(map(encoded, events)))
    with pytest.raises(ValueError, match="unexpected_tool_activity"):
        public_usage(sample)
