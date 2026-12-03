"""Focused offline checks for valuation phrases and saved model read metadata."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.dated_research_model import AXES, build_prompt, digest, encoded, validate_output
from app.services.monitoring_registration_preview import preview_registration
from app.services.research_valuation_v2 import PROFILE, validate_qualitative_valuation
from app.services.stock_chart_saved_research import load_saved_research, saved_ticker_research

ROOT = Path(__file__).resolve().parents[1].parent.parent
SEALED = ROOT / "tm-plugin-08-v2-20261115/private"
TICKER = "086450"


@pytest.fixture
def source():
    path = SEALED / "mcp-research-catalog.json"
    if not path.is_file():
        pytest.skip("Requires the preserved TM-PLUGIN-08 evidence catalog.")
    catalog = json.loads(path.read_bytes())
    followup = json.loads((SEALED / "model-C-input.json").read_bytes())
    _, _, stock = load_saved_research(catalog["research"][TICKER]["MODEL_B"], TICKER)
    return catalog, followup, stock


def valuation_case(text):
    return {
        **{axis: {"statement": "사실과 불확실성을 구분한다."} for axis in ("overall", "newbuyer", "holder_virtual")},
        "valuation": {"state": "MIXED", "refs": ["ratio", "company"], "statement": text},
    }


POLICY = {"state": "ANALYSIS_ENABLED", "ratio_refs": ["ratio"], "economic_refs": ["company"]}


def test_asserted_target_with_space_is_rejected_even_without_a_price_amount():
    for phrase in ("목표 주가", "목표가"):
        result = valuation_case(f"이 배수로 {phrase}를 확정했다.")
        with pytest.raises(ValueError, match="research_valuation_unsupported_relative_or_price_claim"):
            validate_qualitative_valuation(result, POLICY)


def test_spaced_fair_value_and_discount_claims_preserve_unresolved_caveats():
    for phrase in ("적정 주가", "적정 가치", "내재 가치", "상대 할인", "정당 PER"):
        with pytest.raises(ValueError, match="research_valuation_unsupported_relative_or_price_claim"):
            validate_qualitative_valuation(valuation_case(f"{phrase}를 확인했다."), POLICY)
        validate_qualitative_valuation(valuation_case(f"{phrase} 판단 근거가 부족하다."), POLICY)


def response_for(followup, stock, *, stage):
    view = followup["research_view"]
    binding = followup["source_binding"]
    as_of = followup["output_schema"]["properties"]["as_of"]["const"]
    _, schema, catalog = build_prompt(view, binding, stage="BLIND", stock_chart_receipt=stock, analysis_as_of=as_of)
    fixed = ("ticker", "input_digest", "as_of", "NO_SEND", "Strict_NATIVE_STAGE_READY")
    result = {key: schema["properties"][key]["const"] for key in fixed}
    ratio = view[PROFILE]["ratio_refs"][0]
    company = view[PROFILE]["economic_refs"][0]
    states = ("HOLD", "WAIT", "HOLDABLE", "HYPOTHESIS", "UNKNOWN", "POTENTIAL_EXPOSURE", "MIXED", "UNKNOWN")
    result.update({axis: dict(state=state, confidence="LOW", statement="합성 검증 응답.", refs=[company])
                   for axis, state in zip(AXES, states, strict=True)})
    result["valuation"].update(
        statement="영업이익 개선과 순이익 둔화를 함께 보면 배수의 부담은 중립적이다.",
        refs=[ratio, company],
    )
    citations = [next(row for row in catalog["numeric_facts"] if row["ref"] == ref) for ref in (ratio, company)]
    result.update(stage=stage, thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS",
                  what_changes_mind=["후속 실적"], uncertainty=["분모 기간"],
                  adjudication_change_reason="NOT_APPLICABLE_BLIND" if stage == "BLIND" else "합성 검증 응답",
                  citations=[dict(axis="valuation", **row) for row in citations])
    return result, dict(view=view, binding=binding, stage=stage, catalog=catalog)


def test_company_and_ratio_supported_qualitative_valuation_remains_available(source):
    _, followup, stock = source
    result, args = response_for(followup, stock, stage="BLIND")
    for state in ("ATTRACTIVE", "MIXED", "EXPENSIVE", "UNKNOWN"):
        result["valuation"]["state"] = state
        assert validate_output(encoded(result), **args)["valuation"]["state"] == state
    result["valuation"].update(state="MIXED", refs=[result["valuation"]["refs"][0]])
    with pytest.raises(ValueError, match="research_valuation_requires_ratio_and_company_evidence"):
        validate_output(encoded(result), **args)


def test_real_stored_a_b_and_missing_c_report_read_execution_separately(source):
    catalog, _, _ = source
    for generation in ("MODEL_A", "MODEL_B"):
        row = saved_ticker_research(catalog, ticker=TICKER, research_reference=generation)
        expected = catalog["research"][TICKER][generation]["accepted"]
        assert row["stored_model"] == dict(research_reference=generation, acceptance_status="ACCEPTED", stage="ADJUDICATION")
        assert row["model_executed_during_this_call"] is row["new_model_executed"] is False
        assert row["original_model"] == json.loads(Path(expected["path"]).read_bytes())
        assert row["original_model_sha256"] == expected["sha256"]
        assert row["original_model"]["valuation"]["state"] == "UNKNOWN"
    for ticker, reference in ((TICKER, "MODEL_C"), ("123456", "MODEL_B")):
        row = saved_ticker_research(catalog, ticker=ticker, research_reference=reference)
        assert row["status"] == "RESEARCH_NOT_READY"
        assert row["stored_model"]["acceptance_status"] == "UNAVAILABLE"
        assert row["model_executed_during_this_call"] is False
    registration = preview_registration(catalog, {"ticker": TICKER})
    assert (registration["status"], registration["duplicate_status"]) == ("MISSING_INPUT", "NOT_CHECKED")


def test_future_accepted_c_is_distinct_from_the_read_call(tmp_path, source):
    catalog, followup, chart = source
    simulated, args = response_for(followup, chart, stage="ADJUDICATION")
    assert validate_output(encoded(simulated), **args) == simulated
    response = tmp_path / "synthetic-C-accepted.json"
    response.write_bytes(encoded(simulated))
    copy = deepcopy(catalog)
    entry = copy["research"][TICKER]
    c_input = SEALED / "model-C-input.json"
    entry["MODEL_C"] = dict(
        accepted={"path": str(response), "sha256": digest(response.read_bytes())},
        input={"path": str(c_input), "sha256": digest(c_input.read_bytes())},
        stock=entry["MODEL_B"]["stock"],
    )
    row = saved_ticker_research(copy, ticker=TICKER, research_reference="MODEL_C")
    assert row["stored_model"] == dict(research_reference="MODEL_C", acceptance_status="ACCEPTED", stage="ADJUDICATION")
    assert row["original_model"]["valuation"]["state"] == "MIXED"
    assert row["model_executed_during_this_call"] is row["new_model_executed"] is False
    assert "MODEL_C" not in catalog["research"][TICKER]
