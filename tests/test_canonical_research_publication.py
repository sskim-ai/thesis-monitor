"""Synthetic common-stage archives at the MCP publication and approval boundary."""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import json

import pytest

from app.services import canonical_research_publication as publication
from app.services.dated_research_model import digest, encoded
from app.services.monitoring_inventory import _accepted_research
from app.services.monitoring_registration_preview import registration_plan
from app.services.research_holder_context import CONTEXT_ITEMS, bound_common_holder_context
from app.services.research_request_storage import save_stage_request
from app.services.stock_chart_saved_research import saved_ticker_research
from app.services.unified_run_artifacts import durable_json
from app.services.unified_runtime_v2 import CONTRACT as STAGE_CONTRACT
from app.stock_chart_research_mcp import _ticker_research
from scripts.stage_research_publication import stage_publication
from test_research_holder_context import payload, research_case  # noqa: F401


PINS = {"configuration_sha256": "c" * 64, "request_sha256": "b" * 64, "approval_plan_sha256": "a" * 64}


def seal(path, value):
    durable_json(path, value)
    return dict(path=str(path), sha256=digest(path.read_bytes()))


def json_sha(value):
    return digest(encoded(value))


def make_common_archive(root, transport=None, *, delay_seconds=15, model_adjudicated=False):
    scope = (transport or {}).get("request_scope", dict(ticker="ZZFIX", market="us", exchange="NASDAQ",
        analysis_as_of="2026-11-12T23:00:00+00:00", request_id="exact-fixture", run_id="MODEL_EXACT_FIXTURE",
        execution_window=dict(starts_at="2026-11-12T22:00:00+00:00", ends_at="2026-11-13T00:00:00+00:00",
                              completed_session="2026-11-12"), provider_caps={"sec": 6}, max_http=6,
        stock_receipt_sha256=None, context_sha256=None, identity_discovery=False, max_model_attempts=10,
        kiwoom_lane_start_sequence=None))
    pins = {key: (transport or PINS)[key] for key in PINS}
    ticker, market = scope["ticker"], scope["market"]
    generation = f"mcp-{scope['request_id']}-analysis"
    source_generation = f"mcp-{scope['request_id']}-source"
    plan_sha, consumed_sha = "d" * 64, "e" * 64
    is_kr = market == "kr"
    security = dict(ticker=ticker, country=market.upper(), exchange=scope["exchange"], company_name="Fixture issuer",
                    canonical_company_id="DART:00123456" if is_kr else "CIK:0000123456",
                    canonical_security_id="authoritative-fixture-listing",
                    cik=None if is_kr else "0000123456", corp_code="00123456" if is_kr else None,
                    issuer_type="krx" if is_kr else "domestic_us", security_type="common_stock", share_class=None,
                    identity_quality="verified", identity_provider="official_exchange_identity")
    official = dict(issuer=security["canonical_company_id"], currency="KRW" if is_kr else "USD",
                    provider="opendart" if is_kr else "sec_official_identity",
                    received_at=scope["analysis_as_of"], raw_sha256="f" * 64, owner_receipt_sha256="0" * 64,
                    identity_sha256=json_sha(security))
    admission_scope = {key: scope[key] for key in (
        "ticker", "market", "exchange", "request_id", "analysis_as_of", "context_sha256", "stock_receipt_sha256",
        "provider_caps", "max_http", "max_model_attempts", "identity_discovery", "kiwoom_lane_start_sequence")}
    admission_scope.update({key: scope["execution_window"][key] for key in ("starts_at", "ends_at")}, **pins)
    collected_at = (datetime.fromisoformat(scope["analysis_as_of"]) + timedelta(seconds=delay_seconds)).isoformat()
    child = dict(run_id=generation, market=market, cutoff=collected_at, source_generation=source_generation,
                 consumed_source_sha256=consumed_sha, message_ids=[f"MARKET_{market.upper()}", ticker], plan_sha256=plan_sha)
    admission = dict(contract="exact-research-source-admission-v1", purpose="EXACT_RESEARCH_NO_SEND", market=market,
        cutoff=scope["analysis_as_of"], source_generation_id=source_generation, scope=admission_scope,
        bindings={ticker: dict(security_id=security["canonical_security_id"], issuer_id=security["canonical_company_id"],
            security_type=security["security_type"], share_class=security["share_class"], exchange=security["exchange"],
            currency=official["currency"], identity_sha256=official["identity_sha256"])},
        official_receipt=official, calendar=dict(target=scope["execution_window"]["completed_session"]))
    owner_acceptance = dict(contract="same-run-admitted-research-source-v1", source_admission_purpose=admission["purpose"],
        subjects=[ticker], market=market, generation_id=generation, source_generation_id=source_generation,
        source_sha256=consumed_sha, registration_sha256=json_sha(admission), exact_research_scope_sha256=json_sha(admission_scope))
    times = dict(run_id=source_generation, collection_started_at=scope["analysis_as_of"],
                 source_query_cutoff=scope["analysis_as_of"], business_availability_cutoff=collected_at)
    proof = dict(research_scope=admission, security=security, child_binding=child, acceptance=owner_acceptance, time_domains=times)
    identity = {key: security[key] for key in ("ticker", "exchange", "company_name", "canonical_security_id")}
    identity.update(market=market, issuer=security["canonical_company_id"], currency=official["currency"],
                    share_basis=security["security_type"], official_profile_sha256=official["raw_sha256"])
    projection = (transport or {}).get("holder_context")
    holder = None
    b2 = dict(fixture_stage="B2")
    b2_authorization = None
    messages = [dict(message_id=message_id, text=f"Sealed canonical message {message_id}", NO_SEND=True)
                for message_id in child["message_ids"]]
    if projection is not None:
        review = dict(context_sha256=projection["sha256"], state="REDUCE", statement="Exposure may need review.",
                      conditions=["Confirm available position before action."],
                      uses=[dict(item=item, state="NOT_USED", reason="Independently reviewed.") for item in CONTEXT_ITEMS])
        if model_adjudicated:
            private = dict(contract=publication.HOLDER_ADJUDICATION,
                context_sha256=projection["sha256"], projection_sha256=json_sha(projection), projection=projection)
            provider = dict(input={"personal_holder_context": private}, schema={"synthetic_fixture": True})
            b2_request = dict(provider_request=provider, request_sha256=json_sha(provider))
            b2_request["receipt_sha256"] = json_sha(b2_request)
            b2_authorization = dict(request_sha256=b2_request["request_sha256"], fixture="SYNTHETIC_ONLY")
            adjudicated = dict(review=review, rationale="Model fixture independently assessed the private inputs.",
                counterevidence=["The holding remains hypothetical until the position is confirmed."],
                stock_evidence_reviews=[], future_scenario_reviews=[])
            model_output = dict(new_buyer_shadow={"personal_holder_review": adjudicated})
            raw = encoded(model_output)
            attempt = dict(ordinal=1, classification="ACCEPTED", raw_sha256=digest(raw),
                request_sha256=b2_request["request_sha256"], authorization_sha256=json_sha(b2_authorization))
            b2 = dict(output=model_output, output_sha256=json_sha(model_output),
                request_sha256=b2_request["request_sha256"], authorization_sha256=json_sha(b2_authorization),
                attempts=[attempt])
            b2_dir = root / "unified-snapshot-runs" / generation / "b2" / ticker
            for name, value in (("request.json", b2_request), ("authorization.json", b2_authorization),
                                ("accepted.json", b2), ("attempt-1/receipt.json", attempt)):
                seal(b2_dir / name, value)
            (b2_dir / "attempt-1/response.raw").write_bytes(raw)
        stock_context = projection["context"]["stock"]
        messages[1].update(plan_sha256="a" * 64, content_sha256=json_sha(messages[1]["text"]))
        finding = dict(contract="tm-common-private-holder-v1", state="CONSUMED", context_sha256=projection["sha256"],
                       projection_sha256=json_sha(projection), review=review, current=dict(action="REDUCE"), ticker=ticker,
                       canonical_plan_sha256=messages[1]["plan_sha256"], canonical_b2_sha256=json_sha(b2),
                       company_text_sha256=messages[1]["content_sha256"], chart=dict(
                           receipt_reference=stock_context["receipt_reference"], handoff_sha256=stock_context["handoff_sha256"],
                           review_evidence_ids=stock_context["evidence_ids"], independent_view=projection["context"]["independent_analysis"]),
                       calculations=projection["calculations"])
        if model_adjudicated:
            finding["current"]["reason"] = "MODEL_ADJUDICATED_PRIVATE_CONTEXT"
            finding["adjudication"] = dict(contract=publication.HOLDER_ADJUDICATION,
                request_context_sha256=json_sha(private), b2_request_sha256=json_sha(b2_request),
                review_sha256=json_sha(adjudicated), output=adjudicated)
        messages[1]["personal_holder"] = finding
        holder = {key: finding[key] for key in ("context_sha256", "projection_sha256")}
        holder.update(finding=finding, disposition="CONSUMED")
    messages_sha = json_sha(messages)
    cycle = root / "unified-snapshot-runs" / generation
    snapshot = dict(child_binding=child, collection=dict(production_envelope=dict(generation_id=generation),
                    market=market, monitoring_input=dict(source_generation_id=source_generation)))
    outputs, stage_receipts, stage_proofs = {}, [], {}
    for stage in publication.PHASES[1:]:
        request = dict(contract=STAGE_CONTRACT, run_id=generation, stage=stage, snapshot_sha256=json_sha(snapshot),
                       snapshot=snapshot, inputs=dict(outputs), configuration_sha256=pins["configuration_sha256"])
        request_pins = save_stage_request(cycle, request)
        output = (dict(content_sha256=messages_sha, message_count=len(messages)) if stage == "VALIDATE"
                  else dict(messages=messages) if stage == "RENDER" else dict(rows={ticker: dict(
                      result=b2, **({"authorization": b2_authorization} if b2_authorization else {}))})
                  if stage == "B2" else dict(fixture_stage=stage))
        value = dict(runtime_contract=STAGE_CONTRACT, run_id=generation, generation_id=generation,
                     snapshot_sha256=request["snapshot_sha256"], request_sha256=json_sha(request), stage=stage,
                     status="PASS", errors=[], output=output)
        stage_folder = cycle / stage.lower()
        res = seal(stage_folder / "response.json", value)
        outputs[stage] = value
        stage_receipts.append(dict(stage=stage, status="PASS", response_sha256=json_sha(value), **request_pins))
        stage_proofs[stage] = dict(response_sha256=json_sha(value), **request_pins, response_file_sha256=res["sha256"],
            request_ref=(stage_folder / "request.json").relative_to(root).as_posix(),
            response_ref=Path(res["path"]).relative_to(root).as_posix())
    terminal = dict(status="RENDER_VERIFIED_NO_SEND", normal_messages_sent=False, failure_notifications_sent=False,
                    stage_receipts=stage_receipts, messages=messages, messages_sha256=messages_sha, child_binding=child)
    terminal_path = cycle / "terminal.json"
    terminal_pin = seal(terminal_path, terminal)
    seal(root / "source/exact-research-admission.json", admission)
    accepted = dict(contract=publication.RESULT_CONTRACT, status="ACCEPTED_RESEARCH", request_scope=scope, **pins,
        identity=identity, source_sha256=json_sha(proof), source_proof=proof, model_plan_sha256=plan_sha, NO_SEND=True,
        stage_proofs=stage_proofs, terminal=terminal, rendered=dict(messages=messages, messages_sha256=messages_sha),
        terminal_file=dict(path=terminal_path.relative_to(root).as_posix(), sha256=terminal_pin["sha256"]),
        accounting=dict(financial_http=0, model_invocations=5, providers={}), holder=holder)
    seal(root / "RESULT.json", accepted)
    return accepted


def make_catalog(root, accepted, *, stock=None, stock_name=None, context=None, projection=None):
    result_pin = seal(root / "CANONICAL_ACCEPTED.json", accepted)
    scope = accepted["request_scope"]
    source = dict(contract=publication.CONTRACT, request_scope=scope, approved_plan_sha256=accepted["approval_plan_sha256"],
        request_sha256=accepted["request_sha256"], configuration_sha256=accepted["configuration_sha256"],
        stock_receipt_sha256=scope["stock_receipt_sha256"], research_context=context, holder_context=projection,
        accepted_sha256=result_pin["sha256"])
    entry = dict(input=seal(root / "CANONICAL_INPUT.json", source), accepted=result_pin,
                 stock=seal(root / stock_name, stock) if stock else None)
    return {"research": {scope["ticker"]: {scope["run_id"]: entry}}}


@pytest.mark.parametrize('tamper', ['wire_omission', 'expanded_substitution'])
def test_holder_publication_rejects_resealed_model_wire_or_raw_substitution(tmp_path, research_case, tamper):
    stock, original=research_case
    projection=bound_common_holder_context(original,stock)
    scope=make_common_archive(tmp_path/'seed')['request_scope']
    scope=dict(scope,ticker=original['ticker'],analysis_as_of=original['analysis_as_of'],
        stock_receipt_sha256=original['stock_receipt_sha256'],context_sha256=projection['sha256'])
    root=tmp_path/'common'
    accepted=make_common_archive(root,dict(request_scope=scope,holder_context=projection,**PINS),model_adjudicated=True)
    folder=root/'unified-snapshot-runs'/accepted['terminal']['child_binding']['run_id']/'b2'/scope['ticker']
    read=lambda name: json.loads((folder/name).read_bytes())
    request, auth, b2=read('request.json'),read('authorization.json'),read('accepted.json')
    holder=deepcopy(accepted['holder']['finding'])
    if tamper=='wire_omission':
        request['semantic_input']=deepcopy(request['provider_request']['input'])
        request['semantic_input_sha256']=json_sha(request['semantic_input'])
        del request['provider_request']['input']['personal_holder_context']
        request['input_projection']=dict(contract='monitoring-model-input-projection-v1',stage='B2',
            validation_context_sha256=json_sha(request['semantic_input']),
            wire_context_sha256=json_sha(request['provider_request']['input']),
            payload_sha256=json_sha(request['provider_request']),
            removed_fields={'/personal_holder_context':'BACKEND_CUSTODY_HASH'})
        request['request_sha256']=json_sha(request['provider_request'])
        request['receipt_sha256']=json_sha({k:v for k,v in request.items() if k!='receipt_sha256'})
        auth['request_sha256']=request['request_sha256']
        b2.update(request_sha256=request['request_sha256'],authorization_sha256=json_sha(auth))
        b2['attempts'][-1].update(request_sha256=request['request_sha256'],authorization_sha256=json_sha(auth))
        holder['adjudication']['b2_request_sha256']=json_sha(request)
    else:
        # A dishonest expansion retains the original raw response and its hash,
        # but substitutes a model-owned holder judgment in the expanded result.
        b2['wire_output']=deepcopy(b2['output'])
        changed=b2['output']['new_buyer_shadow']['personal_holder_review']
        changed['review']['state']='HOLD'
        holder['review']=deepcopy(changed['review'])
        holder['current']['action']='HOLD'
        holder['adjudication'].update(output=deepcopy(changed),review_sha256=json_sha(changed))
        b2['output_sha256']=json_sha(b2['output'])
    holder['canonical_b2_sha256']=json_sha(b2)
    for name,value in (('request.json',request),('authorization.json',auth),('accepted.json',b2),
                       ('attempt-1/receipt.json',b2['attempts'][-1])):
        seal(folder/name,value)
    with pytest.raises(ValueError,match='holder_model_wire_context_changed|holder_model_raw_changed'):
        publication._check_holder_model_artifacts(folder,holder,b2,dict(authorization=auth))


def test_canonical_artifact_publish_and_exact_registration_preview(tmp_path):
    common = tmp_path / "common"
    accepted = make_common_archive(common)
    publication.validate_stage_artifacts(accepted, common)
    candidate = tmp_path / "candidate"
    catalog = make_catalog(candidate, accepted)
    scope = accepted["request_scope"]
    ticker, reference = scope["ticker"], scope["run_id"]
    operation = dict(action="REGISTER", ticker=ticker, research_reference=reference, market="US", exchange=scope["exchange"],
                     request_id="register-fixture", monitoring_thesis="One test thesis", triggers=["One test trigger"])
    public, writer_plan = registration_plan(catalog, operation)
    assert public["status"] == "APPROVAL_REQUIRED" and public["executed"] is False
    assert writer_plan["archived_identity"]["canonical_security_id"] == accepted["identity"]["canonical_security_id"]
    assert _accepted_research(catalog)[0][ticker]["research_reference"] == reference
    assert registration_plan(catalog, dict(operation, exchange="NYSE"))[0]["status"] == "BLOCKED"
    staged = stage_publication(base=seal(tmp_path / "base.json", {"research": {}}),
                               addition=seal(candidate / "CATALOG.json", catalog), ticker=ticker, generation=reference,
                               destination=tmp_path / "publication")
    actual = saved_ticker_research({"research": {ticker: {reference: staged["entry"]}}}, ticker=ticker,
                                   research_reference=reference)
    assert actual["status"] == "RESEARCH_RESULT_READY" and actual["stored_model"]["stage"] == "RENDER"
    assert actual["canonical_research"]["rendered"] == accepted["rendered"]
    assert actual["analysis_as_of"] == scope["analysis_as_of"] and actual["captured_through"] == accepted["terminal"]["child_binding"]["cutoff"]
    assert "original_model" not in actual and "research_context" not in actual
    preview = _ticker_research(tmp_path, dict(ticker=ticker, market="US", exchange=scope["exchange"],
        research_reference=reference, analysis_as_of=scope["analysis_as_of"]), catalog, None, None)
    assert preview["selected_research"]["result_contract"] == publication.RESULT_CONTRACT
    assert preview["execution_plan"]["actual_model_invocations"] == 0


def test_stage_or_subject_drift_keeps_canonical_out_of_ready(tmp_path):
    common = tmp_path / "common"
    accepted = make_common_archive(common)
    accept_path = common / accepted["stage_proofs"]["A"]["response_ref"]
    accept_path.write_bytes(accept_path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="artifact_changed"):
        publication.validate_stage_artifacts(accepted, common)
    for i, change in enumerate((dict(status="PARTIAL"), dict(rendered=accepted["rendered"] | {"messages_sha256": "5" * 64}),
            dict(identity=accepted["identity"] | {"canonical_security_id": "wrong-listing"}))):
        catalog = make_catalog(tmp_path / f"rejected-{i}", accepted | change)
        result = saved_ticker_research(catalog, ticker=accepted["request_scope"]["ticker"],
                                       research_reference=accepted["request_scope"]["run_id"])
        assert result["status"] == "RESEARCH_NOT_READY" and result["missing"] == ["PINNED_RESEARCH_ARTIFACT_REJECTED"]
    late = make_common_archive(tmp_path / "late-common", delay_seconds=3600)
    catalog = make_catalog(tmp_path / "late-catalog", late)
    assert saved_ticker_research(catalog, ticker=late["request_scope"]["ticker"],
                                research_reference=late["request_scope"]["run_id"])["status"] == "RESEARCH_NOT_READY"


def test_holder_consumed_readback_is_bound_to_the_same_private_receipt(tmp_path, research_case):
    stock, original = research_case
    projection = bound_common_holder_context(original, stock)
    further = make_common_archive(tmp_path / "noctx")
    scope = dict(further["request_scope"], ticker=original["ticker"], analysis_as_of=original["analysis_as_of"],
                 stock_receipt_sha256=original["stock_receipt_sha256"], context_sha256=projection["sha256"])
    transport = dict(request_scope=scope, holder_context=projection, **PINS)
    accepted = make_common_archive(tmp_path / "common", transport)
    publication.validate_stage_artifacts(accepted, tmp_path / "common")
    kwargs = dict(stock=stock, stock_name=original["stock_receipt"], context=original["research_personal_context"],
                  projection=projection)
    catalog = make_catalog(tmp_path / "valid", accepted, **kwargs)
    args = dict(ticker=scope["ticker"], research_reference=scope["run_id"])
    result = saved_ticker_research(catalog, **args)
    # Earlier render-only artifacts remain readable, but are not represented as
    # actual model review and cannot be newly published by the current worker.
    assert result["research_context"] == dict(sha256=projection["sha256"], state="LEGACY_CONTEXT_ONLY")
    assert result["holder_research"]["model"] is None
    assert result["holder_research"]["legacy_projection"]["state"] == "REDUCE"
    with pytest.raises(ValueError, match="model_adjudication_missing"):
        publication.validate_stage_artifacts(accepted, tmp_path / "common", require_holder_adjudication=True)
    modified_projection = deepcopy(projection)
    modified_projection["allowed_states"] = ["HOLD"]
    bad = make_catalog(tmp_path / "invalid", accepted, **(kwargs | {"projection": modified_projection}))
    assert saved_ticker_research(bad, **args)["status"] == "RESEARCH_NOT_READY"


def test_canonical_research_requires_exact_operating_identity_before_isolated_writer(tmp_path, monkeypatch):
    from sqlmodel import Session, SQLModel, create_engine, select

    from app.config import get_settings
    from app.models.security import SecurityMaster
    from app.models.watchlist import WatchlistItem
    from app.services.monitoring_registration_preview import request_registration
    from app.services.research_jobs import ResearchJobs
    from scripts import research_job_worker

    us = make_common_archive(tmp_path / "other-common")
    scope = dict(us["request_scope"], ticker="990001", market="kr", exchange="KOSPI", request_id="kr-exact-fixture")
    accepted = make_common_archive(tmp_path / "kr-common", dict(request_scope=scope, **PINS))
    catalog = make_catalog(tmp_path / "kr-research", accepted)
    jobs = ResearchJobs(tmp_path / "jobs", base_catalog=seal(tmp_path / "catalog.json", catalog), policy={})
    selection = dict(ticker=scope["ticker"], market="KR", exchange=scope["exchange"], request_id="register-exact",
        action="REGISTER", research_reference=scope["run_id"], monitoring_thesis="Explicit local fixture thesis",
        triggers=["One fixture trigger"])
    assert request_registration(jobs, selection)["status"] == "APPROVAL_REQUIRED"
    approved = []
    monkeypatch.setattr(research_job_worker, "confirm_operator_scope", lambda *args: approved.append(args))
    monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path / "writer"))
    engine = create_engine("sqlite://")
    try:
        SQLModel.metadata.create_all(engine)
        security = SecurityMaster.model_validate(accepted["source_proof"]["security"])
        security.canonical_security_id = "different-listing"
        with Session(engine) as session:
            session.add(security)
            session.commit()
            assert not session.exec(select(WatchlistItem)).all()
        session_scope = lambda: Session(engine)
        blocked = research_job_worker.run_registration(jobs, selection["request_id"], session_scope=session_scope)
        assert blocked["status"] == "BLOCKED" and blocked["missing"] == ["OPERATING_IDENTITY_MISMATCH"]
        with Session(engine) as session:
            assert not session.exec(select(WatchlistItem)).all()
            stored_security = session.exec(select(SecurityMaster)).one()
            stored_security.canonical_security_id = accepted["identity"]["canonical_security_id"]
            session.add(stored_security)
            session.commit()
        written = research_job_worker.run_registration(jobs, selection["request_id"], session_scope=session_scope)
        assert written["status"] == "REGISTERED_PENDING_ONBOARDING" and len(approved) == 2
        with Session(engine) as session:
            item = session.exec(select(WatchlistItem)).one()
            assert item.onboarding_state == "PENDING_ONBOARDING" and not item.monitoring_member
    finally:
        engine.dispose()
