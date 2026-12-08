"""Focused checks for TM-PLUGIN-08 valuation assertion scope."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.dated_research_model import AXES, build_prompt, digest, encoded, validate_output
from app.services.monitoring_registration_preview import preview_registration
from app.services.research_valuation_v2 import PROFILE, validate_qualitative_valuation
from app.services.stock_chart_saved_research import load_saved_research, saved_ticker_research

ROOT = Path(__file__).resolve().parents[1].parent.parent
V2 = ROOT / "tm-plugin-08-v2-20261115"
CLOSURE = ROOT / "tm-plugin-08-v2-closure-20261115"
TICKER = "086450"
CLAIM_ERROR = "research_valuation_unsupported_relative_or_price_claim"
POLICY = {"state": "ANALYSIS_ENABLED", "ratio_refs": ["ratio"], "economic_refs": ["company"]}
FIRST_FAILURE = CLOSURE / "private/approved-model-C-20261115/BLIND/response.json"


def case(text):
    return {
        **{axis: {"statement": "근거로 뒷받침되는 제한적인 해석이다."}
           for axis in ("overall", "newbuyer", "holder_virtual")},
        "valuation": {"state": "MIXED", "refs": ["ratio", "company"], "statement": text},
    }


def test_original_blind_negation_is_not_a_price_or_relative_claim():
    raw = FIRST_FAILURE.read_bytes()
    assert digest(raw) == "e63d6eae678dbc4708eb535ab9878efa3937f12a0be998304756ef983beb8386"
    expected = "이는 사업 증거에 비춘 질적 판단이며 동종사·과거 대비 저평가나 절대 적정가의 판정이 아니다."
    assert expected in json.loads(raw)["valuation"]["statement"]
    validate_qualitative_valuation(case(expected), POLICY)


def test_clear_negations_preserve_economic_interpretation():
    phrases = (
        "저평가 여부를 판정하지 않았다.",
        "목표주가를 산정하지 않았다.",
        "목표주가를 산출할 근거가 부족하며, 신규 매수 시점은 추가 확인이 필요하다.",
        "저평가라고 단정하지 않는다.",
        "상대적 저평가 여부는 미확정이다.",
    )
    for text in phrases:
        validate_qualitative_valuation(case(text), POLICY)


def test_ambiguous_peers_language_warns_without_rejecting(caplog):
    with caplog.at_level("WARNING"):
        validate_qualitative_valuation(case("동종업계 대비 비싸 보인다."), POLICY)
    assert any("research_valuation_ambiguous_claim axis=valuation" in line for line in caplog.messages)


def test_unfounded_numeric_target_current_price_and_peer_discount_still_block():
    texts = (
        "동종기업 대비 32% 저평가가 확정됐다.",
        "동종사보다 30% 저평가",
        "목표 주가 30,000원이 타당하다.",
        "목표 주가를 이 배수로 확정했다.",
        "공식 완료 종가는 24,900원이다.",
    )
    for text in texts:
        with pytest.raises(ValueError, match=CLAIM_ERROR):
            validate_qualitative_valuation(case(text), POLICY)


def test_negated_separate_claim_does_not_clear_affirmative_claim():
    texts = (
        "확실히 저평가다. 하지만 목표가는 산정하지 않았다.",
        "저평가가 확정됐고 목표 주가는 산정하지 않았다.",
        "목표 주가 30,000원이다, 저평가 여부는 미확정이다.",
        "목표 주가 30,000원이다. 분모 기간은 미확인이다.",
        "목표 주가 30,000원이 타당하고 비교자료 부족이다.",
    )
    for text in texts:
        with pytest.raises(ValueError, match=CLAIM_ERROR):
            validate_qualitative_valuation(case(text), POLICY)


@pytest.fixture
def sealed():
    paths = json.loads((V2 / "private/mcp-research-catalog.json").read_bytes())
    source = json.loads((V2 / "private/model-C-input.json").read_bytes())
    _, _, stock = load_saved_research(paths["research"][TICKER]["MODEL_B"], TICKER)
    return paths, source, stock


def draft(sealed):
    _, model_input, stock = sealed
    view = model_input["research_view"]
    binding = model_input["source_binding"]
    as_of = model_input["output_schema"]["properties"]["as_of"]["const"]
    _, schema, catalog = build_prompt(view, binding, stage="BLIND",stock_chart_receipt=stock,analysis_as_of=as_of)
    properties = schema["properties"]
    result = {key:properties[key]["const"] for key in ("ticker","input_digest","as_of","NO_SEND","Strict_NATIVE_STAGE_READY")}
    ratio = view[PROFILE]["ratio_refs"][0]
    company = view[PROFILE]["economic_refs"][0]
    states = ("HOLD","WAIT","HOLDABLE","HYPOTHESIS","UNKNOWN","POTENTIAL_EXPOSURE","MIXED","UNKNOWN")
    result.update({axis:dict(state=state, confidence="LOW", statement="합성 검증 응답.",refs=[company])
                   for axis,state in zip(AXES,states,strict=True)})
    result["valuation"].update(statement="PER 16.37배와 PBR 1.62배는 조회치다. 영업 개선과 순이익 둔화를 고려할 때 배수 평가는 중립적이다.",
                               refs=[ratio,company])
    cited = [next(f for f in catalog["numeric_facts"] if f["ref"]==key) for key in (ratio,company)]
    result.update(stage="BLIND",thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS",
        what_changes_mind=["후속 실적"],uncertainty=["분모 기간"],adjudication_change_reason="NOT_APPLICABLE_BLIND",
        citations=[dict(axis="valuation",**item) for item in cited])
    return result,dict(view=view,binding=binding,stage="BLIND",catalog=catalog)


def test_eligible_ratio_and_quarterly_business_support_allow_multiple_states(sealed):
    response,args=draft(sealed)
    for value in ("ATTRACTIVE","MIXED","EXPENSIVE","UNKNOWN"):
        response["valuation"]["state"]=value
        assert validate_output(encoded(response),**args)["valuation"]["state"]==value
    response["valuation"]["state"]="MIXED"
    response["valuation"]["refs"].pop()
    with pytest.raises(ValueError,match="research_valuation_requires_ratio_and_company_evidence"):
        validate_output(encoded(response),**args)


def test_exact_output_and_numeric_sources_remain_strict(sealed):
    template,args=draft(sealed)
    for axis,key,value,expected in (
        ("top","ticker","005930","exact_output_binding_mismatch:ticker"),
        ("top","as_of","2026-11-16T15:30:18.983231+09:00","exact_output_binding_mismatch:as_of"),
        ("ratio","value",18.0,"numeric_value_unit_period_basis_mismatch"),
        ("ratio","period","2026-11-16","numeric_value_unit_period_basis_mismatch"),
        ("ratio","unit","KRW","numeric_value_unit_period_basis_mismatch"),
    ):
        changed=deepcopy(template)
        target=changed if axis=="top" else changed["citations"][0]
        target[key]=value
        with pytest.raises(ValueError,match=expected):
            validate_output(encoded(changed),**args)
    changed=deepcopy(template)
    changed["valuation"]["refs"].append("unavailable-research-source")
    with pytest.raises(ValueError,match="unknown_reference:valuation"):
        validate_output(encoded(changed),**args)


def test_saved_model_b_and_unissued_c_stay_separate_and_no_send(sealed):
    paths,_,_=sealed
    entry=paths["research"][TICKER]["MODEL_B"]["accepted"]
    raw=Path(entry["path"]).read_bytes()
    assert digest(raw)==entry["sha256"]
    source=json.loads(raw)
    assert [source[axis]["state"] for axis in ("overall","newbuyer","holder_virtual","valuation")]==[
        "HOLD","WAIT","HOLDABLE","UNKNOWN"]
    assert source["valuation"]["confidence"]=="LOW" and source["NO_SEND"] is True
    result=saved_ticker_research(paths,ticker=TICKER,research_reference="MODEL_C")
    assert result["status"]=="RESEARCH_NOT_READY"
    assert result["model_executed_during_this_call"] is False and result["NO_SEND"] is True
    registration=preview_registration(paths,{"ticker":TICKER})
    assert (registration["status"],registration["duplicate_status"],registration["NO_SEND"])==(
        "MISSING_INPUT","NOT_CHECKED",True)
