"""Focused offline tests for the valuation and MCP follow-up."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

pytest.importorskip("mcp")
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from app.models.company import Company
from app.models.security import SecurityMaster
from app.models.thesis import InvestmentThesis
from app.models.watchlist import WatchlistItem
from app.services.dated_research_model import AXES, build_prompt, digest, encoded, validate_output
from app.services.monitoring_registration_preview import detached_registration_preview
from app.services.research_valuation_v2 import ANALYSIS_KIND, PROFILE, apply_research_valuation
from app.services.stock_chart_saved_research import load_saved_research, saved_ticker_research
from app.stock_chart_research_mcp import ACCEPT, RESEARCH, REGISTRATION_PREVIEW, SAVED_RESEARCH
from scripts.dated_research_dispatch import prepare_input

REPO = Path(__file__).resolve().parents[1]
PRIVATE = REPO.parent / "private"
TICKER = "086450"


@pytest.fixture
def sealed():
    control = PRIVATE / "mcp-research-catalog.json"
    if not control.is_file():
        pytest.skip("Requires the isolated TM-PLUGIN-08 evidence catalog.")
    catalog = json.loads(control.read_bytes())
    source, model, stock = load_saved_research(catalog["research"][TICKER]["MODEL_B"], TICKER)
    c = json.loads((PRIVATE / "model-C-input.json").read_bytes())
    return catalog, source, model, stock, c


def capture_fixture(old, *, ticker=TICKER):
    security = dict(ticker=ticker, country="KR", exchange="KOSDAQ", canonical_security_id=f"KOSDAQ:{ticker}",
                    corp_code="00114808")
    prior = REPO.parent.parent / "tm-plugin-07-20261115/private/valuation-policy-fix/live/result.json"
    detail = json.loads(prior.read_bytes())["detail_receipt"]
    return dict(security=security, detail_receipt=detail, scope="RESEARCH_ONLY", delivery="NO_SEND", active=False,
                production_eligible=False, current_price_qualified=False, direction_allowed=False,
                metrics=[deepcopy(row["original_fact"]) for row in old["valuation"]])


def test_both_live_ratios_are_evaluable_with_unknown_metric_period(sealed):
    _, _, _, stock, c = sealed
    view = c["research_view"]
    status = view[PROFILE]
    assert status["state"] == "ANALYSIS_ENABLED" and status["new_judgment"] is None
    assert status["overall_direction_use"] is False and status["production_eligible"] is False
    assert status["fair_value"] == status["target_price"] == "NOT_ISSUED"
    assert status["relative_undervaluation"] == "UNCONFIRMED"
    assert [(row["metric"],row["value"]) for row in view["valuation"]] == [("PER",16.37),("PBR",1.62)]
    assert all(row["original_fact"]["metric_asof"] is None and
               row["original_fact"]["underlying_denominator_period"] is None for row in view["valuation"])
    _, _, catalog = model_c(sealed)
    assert len([r for r in catalog["refs"].values() if r["kind"] == ANALYSIS_KIND]) == 2


def test_one_eligible_ratio_survives_other_provider_field_denied(sealed):
    view = sealed[1]["research_view"]
    capture = capture_fixture(view)
    capture["metrics"][0].update(state="UNAVAILABLE_PROVIDER_SENTINEL", value=None, display_eligible=False)
    updated, state = apply_research_valuation(view, capture)
    assert state["state"] == "ANALYSIS_ENABLED"
    assert state["fields"]["PER"]["state"] == "UNAVAILABLE_PROVIDER_SENTINEL"
    assert [r["metric"] for r in updated["valuation"]] == ["PBR"]


def test_individual_ratio_identity_raw_and_value_failures(sealed):
    view = sealed[1]["research_view"]
    for edits, reason in (
        (dict(returned_security_id="123456"), "UNAVAILABLE_SECURITY_IDENTITY"),
        (dict(raw_field="0"), "UNAVAILABLE_PROVIDER_FIELD"),
        (dict(value=-1), "UNAVAILABLE_PROVIDER_FIELD"),
        (dict(value="NaN"), "UNAVAILABLE_PROVIDER_FIELD"),
        (dict(value=18,raw_field="18"), "UNAVAILABLE_ORIGINAL_FIELD_BINDING"),
        (dict(same_session_recomputation=True), "UNAVAILABLE_SOURCE_PERMISSION"),
    ):
        capture = capture_fixture(view)
        capture["metrics"][0].update(edits)
        updated, status = apply_research_valuation(view,capture)
        assert status["fields"]["PER"]["state"] == reason
        assert [r["metric"] for r in updated["valuation"]] == ["PBR"]
    empty, state = apply_research_valuation(view, None)
    assert empty["valuation"] == [] and state["state"] == "INSUFFICIENT_EVIDENCE"


def test_general_kr_subject_and_no_us_policy_inheritance(sealed):
    old = deepcopy(sealed[1]["research_view"])
    old["ticker"] = "123456"
    for row in old["valuation"]:
        fact = row["original_fact"]
        fact.update(requested_security_id="123456", returned_security_id="123456",
                    canonical_security_id="KOSDAQ:123456")
    capture = capture_fixture(old,ticker="123456")
    assert apply_research_valuation(old,capture)[1]["state"] == "INSUFFICIENT_EVIDENCE"
    for row in old["financial_observations"]:
        row["original_fields"]["source_ticker"] = "123456"
    for row in old["business_mechanism"]["source_context"]:
        row["ticker"] = "123456"
    assert apply_research_valuation(old,capture)[1]["state"] == "ANALYSIS_ENABLED"
    old["ticker"] = "AMEX"
    old["market"] = "US"
    untouched, status = apply_research_valuation(old,capture)
    assert untouched == old and status["state"] == "NOT_APPLICABLE"


def model_c(sealed):
    _, _, model, stock, c = sealed
    prompt, schema, catalog = build_prompt(c["research_view"], c["source_binding"],
        stage="BLIND",stock_chart_receipt=stock,analysis_as_of=model["as_of"])
    assert prompt == c["prompt"].encode()
    return prompt,schema,catalog


def draft(sealed, valuation_state):
    _, schema, catalog = model_c(sealed)
    c = sealed[4]
    fields = schema["properties"]
    result = {k: fields[k]["const"] for k in ("ticker","input_digest","as_of","NO_SEND","Strict_NATIVE_STAGE_READY")}
    refs = c["research_view"][PROFILE]
    ratio = refs["ratio_refs"][0]
    company = refs["economic_refs"][0]
    opinions = ("HOLD","WAIT","HOLDABLE","HYPOTHESIS","UNKNOWN","POTENTIAL_EXPOSURE",valuation_state,"UNKNOWN")
    result.update({axis:dict(state=state,confidence="LOW",statement="합성 테스트 응답.",refs=[company])
                   for axis,state in zip(AXES,opinions,strict=True)})
    result["valuation"]["refs"] = [ratio,company]
    result["valuation"]["statement"] = "영업이익 개선과 순이익 약화를 함께 보면 배수 해석은 균형적이다."
    ratio_numeric = next(f for f in catalog["numeric_facts"] if f["ref"]==ratio)
    company_numeric = next(f for f in catalog["numeric_facts"] if f["ref"]==company)
    result.update(stage="BLIND",thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS",
                  what_changes_mind=["후속 실적"],uncertainty=["산정기간"],
                  adjudication_change_reason="NOT_APPLICABLE_BLIND",
                  citations=[dict(axis="valuation",**ratio_numeric),dict(axis="valuation",**company_numeric)])
    return result,dict(view=c["research_view"],binding=c["source_binding"],stage="BLIND",catalog=catalog)


def test_qualitative_states_are_available_without_forcing_a_result(sealed):
    for state in ("ATTRACTIVE","MIXED","EXPENSIVE","UNKNOWN"):
        result, args = draft(sealed, state)
        assert validate_output(encoded(result),**args)["valuation"]["state"] == state
    result, args = draft(sealed,"ATTRACTIVE")
    result["valuation"]["refs"].pop()
    with pytest.raises(ValueError,match="requires_ratio_and_company_evidence"):
        validate_output(encoded(result),**args)


def test_unavailable_valuation_never_gets_an_evaluative_state(sealed):
    old = deepcopy(sealed[1]["research_view"])
    old["business_mechanism"]["source_context"] = []
    view, policy = apply_research_valuation(old,capture_fixture(old))
    c = dict(sealed[4],research_view=view)
    c["source_binding"] = dict(c["source_binding"],research_view_sha256=digest(encoded(view)))
    c["prompt"] = build_prompt(view,c["source_binding"],stage="BLIND",
                                   stock_chart_receipt=sealed[3],analysis_as_of=sealed[2]["as_of"])[0].decode()
    assert policy["state"] == "INSUFFICIENT_EVIDENCE"
    assert "Keep valuation UNKNOWN." in c["prompt"]


def test_unproved_price_relative_value_and_direction_are_rejected(sealed):
    result, args = draft(sealed,"MIXED")
    for statement in ("동종사보다 저평가다.","동종기업보다 싸지만 적정가격은 미확정이다.",
                      "목표주가 30,000원이다.","추정 EPS를 확인했다."):
        altered = deepcopy(result)
        altered["valuation"]["statement"] = statement
        with pytest.raises(ValueError,match="research_valuation_"):
            validate_output(encoded(altered),**args)
    outside = deepcopy(result)
    outside["overall"]["statement"] = "목표가 40000원이다."
    with pytest.raises(ValueError,match="unsupported_relative_or_price_claim"):
        validate_output(encoded(outside),**args)
    for axis in ("overall","newbuyer","holder_virtual"):
        altered = deepcopy(result)
        altered[axis]["refs"].append(result["valuation"]["refs"][0])
        with pytest.raises(ValueError,match="research_ratio_analysis_outside_valuation:"+axis):
            validate_output(encoded(altered),**args)


def registration_sample():
    return dict(ticker="123456", company_name="Fixture issuer", exchange="KOSDAQ", country="KR",
                canonical_company_id="DART:01234567",canonical_security_id="KOSDAQ:123456",
                corp_code="01234567",dart_profile_raw_sha256="1"*64)


def test_detached_preview_gates_intent_thesis_trigger_and_identity():
    identity = registration_sample()
    records = {"duplicate_check": True}
    basic = {"ticker":"123456"}
    assert detached_registration_preview(basic,observed_identity=identity,records=records)["status"] == "MISSING_INPUT"
    arguments = dict(basic,registration_requested=True,monitoring_thesis="재무 확인",triggers=["영업이익 공시"])
    result=detached_registration_preview(arguments,observed_identity=identity,records=records)
    assert result["status"] == "ELIGIBLE_FOR_REQUEST" and result["NO_SEND"] is True
    assert result["ACTIVE_changed"] is result["production_eligible"] is result["telegram_eligible"] is False
    assert detached_registration_preview(dict(arguments,exchange="KOSPI"),observed_identity=identity,
                                         records=records)["status"] == "IDENTITY_BLOCKED"
    assert detached_registration_preview(arguments,observed_identity=identity)["duplicate_status"] == "NOT_CHECKED"


def test_sqlite_fixture_duplicate_uses_original_canonical_checks_without_writer(tmp_path):
    cutoff = datetime(2026,11,16,tzinfo=timezone.utc)
    path = tmp_path/"isolated-registration.db"
    engine = create_engine(f"sqlite:///{path}")
    classes = (WatchlistItem, SecurityMaster, Company, InvestmentThesis)
    SQLModel.metadata.create_all(engine,tables=[c.__table__ for c in classes])
    ident = registration_sample()
    ticker, name, exchange = (ident[k] for k in ("ticker","company_name","exchange"))
    with Session(engine) as session:
        session.add_all((
            WatchlistItem(ticker=ticker,company_name=name,exchange=exchange,active=True,created_at=cutoff),
            SecurityMaster.model_validate(ident | dict(updated_at=cutoff,identity_quality="verified",
                                            issuer_type="domestic",identity_provider="opendart")),
            Company(ticker=ticker,company_name=name,exchange=exchange,created_at=cutoff),
            InvestmentThesis(ticker=ticker,core_thesis="private synthetic content",version=1,created_at=cutoff),
        ))
        session.commit()
    before=path.read_bytes()
    with Session(engine) as session:
        records={key:session.exec(select(c)).one() for key,c in zip(("item","security","company","thesis"),classes)}
        records["duplicate_check"]=True
        result=detached_registration_preview({"ticker":ticker},records=records,cutoff=cutoff)
        assert result["status"]=="ALREADY_REGISTERED" and result["canonical_read_only_checks"]["active"] is True
        assert not session.dirty and not session.new and "private synthetic content" not in str(result)
        session.rollback()
    engine.dispose()
    assert path.read_bytes()==before


@asynccontextmanager
async def session_for(directory, *, configured):
    args=["-B","-m","app.stock_chart_research_mcp","--artifact-dir",str(directory)]
    if configured:
        path=PRIVATE/"mcp-research-catalog.json"
        args+=["--research-catalog",str(path),"--research-catalog-sha256",digest(path.read_bytes())]
    params=StdioServerParameters(command=sys.executable,args=args,env={"PYTHONDONTWRITEBYTECODE":"1"},cwd=REPO)
    async with stdio_client(params) as (read,write):
        async with ClientSession(read,write,read_timeout_seconds=20) as client:
            await client.initialize()
            yield client


def test_stdio_additive_tools_and_saved_generations_with_independent_readback(tmp_path,sealed):
    tmp_path.chmod(0o700)
    catalog,_,historical,_,_ = sealed
    async def verify():
        async with session_for(tmp_path,configured=False) as original:
            previous=(await original.list_tools()).tools
        async with session_for(tmp_path,configured=True) as current:
            tools=(await current.list_tools()).tools
            assert [tool.name for tool in tools] == [ACCEPT,RESEARCH,SAVED_RESEARCH,REGISTRATION_PREVIEW]
            assert tools[:2]==previous and all(t.annotations.read_only_hint is True for t in tools[2:])
            b=(await current.call_tool(SAVED_RESEARCH,{"ticker":TICKER,"research_reference":"MODEL_B"})).structured_content
            a=(await current.call_tool(SAVED_RESEARCH,{"ticker":TICKER,"research_reference":"MODEL_A"})).structured_content
            assert b["original_model"]==historical and b["NO_SEND"] is True
            assert a["original_model"]["as_of"]!=b["original_model"]["as_of"]
            assert a["provider_ratios"]==[] and a["thesis_dated_sr"] is None
            assert b["research_valuation_v2"]["new_judgment"] is None
            assert b["research_valuation_v2"]["state"]=="ANALYSIS_ENABLED"
            assert b["stock"]["source"]["bar_as_of_label"]=="2026-11-11"
            assert b["thesis_dated_sr"]["as_of"]=="2026-11-12"
            assert b["technical_use"]["stock_scores_added"]==b["technical_use"]["independent_overlapping_stock_flow_added"]==0
            assert len(b["stock"]["evidence_ids"])==len(b["thesis_dated_sr"]["SR"]["numeric_bindings"])==4
            for t,ref in ((TICKER,"MODEL_C"),("123456","MODEL_B"),("ACME","MODEL_B")):
                result=await current.call_tool(SAVED_RESEARCH,{"ticker":t,"research_reference":ref})
                assert result.structured_content["status"]=="RESEARCH_NOT_READY" and not result.is_error
            p=(await current.call_tool(REGISTRATION_PREVIEW,{"ticker":TICKER})).structured_content
            assert p["status"]=="MISSING_INPUT" and p["duplicate_status"]=="NOT_CHECKED"
            assert p["monitoring_registration"]=="NOT_EXECUTED"
        async with session_for(tmp_path,configured=True) as new_process:
            b2=(await new_process.call_tool(SAVED_RESEARCH,{"ticker":TICKER,"research_reference":"MODEL_B"})).structured_content
            assert encoded(b2)==encoded(b)
        assert b["original_model_sha256"]==catalog["research"][TICKER]["MODEL_B"]["accepted"]["sha256"]
        result=dict(tool_names=[tool.name for tool in tools],old_tool_schemas_match=True,
                    readback="MATCH",model_B_content_sha256=digest(encoded(b)),ticker=TICKER,
                    registration=p,model_A_valuation=a["original_model"]["valuation"]["state"],
                    model_B_valuation=b["original_model"]["valuation"]["state"],model_C_status="RESEARCH_NOT_READY")
        (PRIVATE/"MCP_STDIO_EVIDENCE.json").write_bytes(encoded(result))
    asyncio.run(verify())
    assert list(tmp_path.iterdir())==[]


def test_tampered_artifact_and_sealed_model_c_rebind(sealed):
    catalog, _, historic, _, c = sealed
    bad = deepcopy(catalog)
    bad["research"][TICKER]["MODEL_B"]["accepted"]["sha256"] = "0"*64
    assert saved_ticker_research(bad,ticker=TICKER,research_reference="MODEL_B")["missing"] == ["PINNED_RESEARCH_ARTIFACT_REJECTED"]
    stock = Path(catalog["research"][TICKER]["MODEL_B"]["stock"]["path"])
    path=PRIVATE/"model-C-input.json"
    proof=prepare_input(path, source_sha256=digest(path.read_bytes()),prompt_sha256=digest(c["prompt"].encode()),
            receipt_dir=stock.parent,receipt_name=stock.name,ticker=TICKER,as_of=historic["as_of"])
    assert b'"accepted_blind":null' in proof.prompt and proof.view[PROFILE]["new_judgment"] is None
