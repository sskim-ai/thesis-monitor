"""Action-boundary tests. Live-source inputs are immutable, pre-existing local receipts."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

from app.action_schema import STOCK_CHART_RESEARCH_PATH as PATH, build_action_schema
from app.api.routes_stock_chart_research import stock_chart_research_router
from app.config import get_settings
from app.database import get_session
from app.models.security import SecurityMaster
from app.services.dated_research_model import AXES, INPUT_LIMIT, encoded, validate_output
from app.services.stock_chart_handoff import MAX_BYTES, load_handoff_receipt


@pytest.fixture(scope="module")
def replay():
    source = os.environ.get("TM_PLUGIN_04_REPLAY_INPUTS")
    if not source:
        pytest.skip("Set TM_PLUGIN_04_REPLAY_INPUTS to the private TM-PLUGIN-03 replay-inputs.json")
    return json.loads(Path(source).read_bytes())


def saved_export(replay, ticker="086450"):
    source = replay["cases"][ticker]
    directory = Path(source["directory"])
    record = load_handoff_receipt(source["receipt"], artifact_dir=directory)
    return source["receipt"], record["handoff"]


def harness(directory, *, archive=None, sha=None):
    api = FastAPI()
    api.include_router(stock_chart_research_router(directory, archive=archive, archive_sha=sha))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SecurityMaster.__table__.create(engine)
    operations = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_sql(_conn, _cursor, statement, _params, _context, _many):
        operations.append(statement.split()[0])

    def isolated_session():
        with Session(engine) as session:
            yield session

    api.dependency_overrides[get_session] = isolated_session
    client = TestClient(api, headers={"X-Action-API-Key": get_settings().action_api_key})
    return client, api, engine, operations


def test_opt_in_default_schema_and_existing_action_auth(tmp_path):
    from app.main import app

    production_default = TestClient(app)
    assert production_default.post(PATH, json={}).status_code == 404
    assert PATH not in production_default.get("/action-openapi.json").json()["paths"]
    with pytest.raises(ValueError, match="stock_chart_research_route_not_mounted"):
        build_action_schema(app, include_stock_chart_research=True)

    client, candidate, engine, operations = harness(tmp_path)
    assert PATH not in build_action_schema(candidate)["paths"]
    schema = build_action_schema(candidate, include_stock_chart_research=True)
    route = schema["paths"][PATH]
    for method in ("get", "post"):
        security = route[method]["security"][0]
        scheme = schema["components"]["securitySchemes"][next(iter(security))]
        assert scheme["name"] == "X-Action-API-Key"

    def check_refs(value):
        if isinstance(value, dict):
            if "$ref" in value:
                target = schema
                for part in value["$ref"].removeprefix("#/").split("/"):
                    target = target[part.replace("~1", "/").replace("~0", "~")]
                assert isinstance(target, dict)
            for item in value.values():
                check_refs(item)
        elif isinstance(value, list):
            for item in value:
                check_refs(item)

    check_refs(route)
    no_key = TestClient(candidate)
    assert no_key.post(PATH, content=b" " * (MAX_BYTES + 1)).status_code == 401
    assert no_key.get(PATH).status_code == 401
    assert client.get(PATH, headers=[(b"X-Action-API-Key", b"\xff")]).status_code == 401
    assert not operations and not list(tmp_path.iterdir())
    engine.dispose()


def test_http_intake_research_and_fresh_process_readback(replay, tmp_path):
    archive, archive_sha = Path(replay["company_archive"]), replay["company_archive_sha256"]
    client, _, engine, operations = harness(tmp_path, archive=archive, sha=archive_sha)
    results = {}
    for ticker, expected_day, currency, count in (
        ("086450", "2026-11-11", "KRW", 4),
        ("005930", "2026-11-12", "KRW", 3),
        ("MU", "2026-11-11", "USD", 3),
    ):
        receipt, handoff = saved_export(replay, ticker)
        if ticker == "086450":
            source = Path(replay["cases"][ticker]["directory"]) / "exact-mcp-response.json"
            raw = source.read_bytes()
            assert hashlib.sha256(raw).hexdigest() == replay["host_export_sha256"]
            assert (handoff["code_decision"]["grade"], handoff["code_decision"]["setup"]) == ("B", "PULLBACK")
        else:
            raw = encoded(handoff)
            assert handoff["origin"]["kind"] == "USER_SYMBOL_QUERY"
        response = client.post(PATH, content=raw, headers={"Content-Type": "application/json"})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "accepted": True, "intake_status": "STORED", "technical_context_status": "RESEARCH_REFERENCE_ONLY",
            "identity_status": "IDENTITY_PENDING", "receipt_reference": receipt,
            "monitoring_registration": "UNCHANGED", "model_executed": False, "NO_SEND": True,
        }
        record = load_handoff_receipt(receipt, artifact_dir=tmp_path)
        assert encoded(record["handoff"]) == encoded(handoff)
        assert record["handoff"]["quality"]["source_authenticity_status"] == "NOT_CERTIFIED"
        assert record["handoff"]["source"]["price_basis"] == "INPUT_DAILY_CLOSE_NOT_LIVE_QUOTE"
        query = dict(receipt_reference=receipt, analysis_as_of=replay["analysis_as_of"])
        response = client.get(PATH, params=query)
        assert response.status_code == 200, response.text
        summary = response.json()
        assert summary["technical_evidence_count"] == count
        assert (summary["chart_bar_as_of_label"], summary["currency"]) == (expected_day, currency)
        assert summary["decision"] is None and not summary["model_executed"]
        assert summary["NO_SEND"] and not summary["Strict_NATIVE_STAGE_READY"]
        assert "model_input" not in summary and "external_technical_reference" not in summary
        if ticker == "086450":
            assert summary["state"] == "COMPANY_EVIDENCE_UNAVAILABLE"
            assert summary["research_prompt_bytes"] is summary["company_evidence_as_of"] is None
        else:
            assert summary["state"] == "COMPANY_RESEARCH_INPUT_READY"
            assert 0 < summary["research_prompt_bytes"] < INPUT_LIMIT
            assert summary["company_evidence_as_of"].startswith("2026-11-06")
        results[ticker] = dict(query=query, expected=summary)

    assert operations == ["SELECT"] * 6
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    assert len(before) == 3
    client.close()
    engine.dispose()
    env = {
        "PATH": os.defpath,
        "THESIS_MONITOR_ENV_FILE": "",
        "DATABASE_URL": "sqlite://",
        "ENABLE_LIVE_PROVIDERS": "false",
        "ACTION_API_KEY": get_settings().action_api_key,
        "STOCK_CHART_RESEARCH_DIR": str(tmp_path),
        "STOCK_CHART_RESEARCH_ARCHIVE": str(archive),
        "STOCK_CHART_RESEARCH_ARCHIVE_SHA256": archive_sha,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    run = subprocess.run([sys.executable, "-c", """
import json, sys
from fastapi.testclient import TestClient
from sqlalchemy import event
from app.config import get_settings
from app.database import engine
from app.main import app
from app.models.security import SecurityMaster
from app.action_schema import STOCK_CHART_RESEARCH_PATH

def guard(name, args):
    if name in {'socket.getaddrinfo','socket.connect','socket.sendto','subprocess.Popen','os.system'}:
        raise RuntimeError(name)
sys.addaudithook(guard)
SecurityMaster.__table__.create(engine)
sql = []
@event.listens_for(engine, 'before_cursor_execute')
def record(_conn, _cursor, statement, _params, _context, _many):
    sql.append(statement.split()[0])
client = TestClient(app, headers={'X-Action-API-Key': get_settings().action_api_key})
for case in json.load(sys.stdin).values():
    r = client.get(STOCK_CHART_RESEARCH_PATH, params=case['query'])
    assert r.status_code == 200, r.text
    assert r.json() == case['expected']
assert sql == ['SELECT'] * 3
client.close()
print('READBACK_MATCHED=3')
"""], input=json.dumps(results), text=True, capture_output=True, env=env, timeout=30, check=True)
    assert run.stdout.strip() == "READBACK_MATCHED=3"
    assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    print(json.dumps(results, ensure_ascii=False, sort_keys=True))


def test_wire_rejects_oversize_duplicate_key_and_unknown_wrapper(tmp_path):
    client, _, engine, queries = harness(tmp_path)
    request = client.build_request("POST", PATH, content=b" " * (MAX_BYTES + 1),
                                   headers={"Content-Type": "application/json"})
    del request.headers["content-length"]
    response = client.send(request)
    assert response.status_code == 413 and response.json()["detail"]["intake_status"] == "REJECTED"
    assert client.post(PATH, content=b"{}").status_code == 415
    for data in (b'{"x":1,"x":2}', b'{"status":"OK","handoff":{},"extra":"wire"}', b'{"x":NaN}', b'{'):
        response = client.post(PATH, content=data, headers={"Content-Type": "application/json"})
        assert response.status_code == 422 and response.json()["detail"]["reason"] == "invalid_stock_chart_handoff"
    assert not queries and not list(tmp_path.iterdir())
    engine.dispose()


def test_invalid_wire_cannot_target_storage_or_promote_authority(replay, tmp_path):
    client, _, engine, queries = harness(tmp_path)
    _, original = saved_export(replay)
    for field, patch in [
        ("source", {"snapshot_id": "../escaped"}),
        ("source", {"bar_as_of_label": "2026-11-12"}),
        ("source", {"price_basis": "CURRENT_QUOTE"}),
        ("instrument", {"symbol": "000000"}),
        ("instrument", {"market": "US", "currency": "USD"}),
        ("quality", {"source_authenticity_status": "CERTIFIED"}),
    ]:
        candidate = deepcopy(original)
        candidate[field].update(patch)
        response = client.post(PATH, json=candidate)
        assert response.status_code == 422 and response.json()["detail"]["accepted"] is False
    assert not queries and not list(tmp_path.iterdir())
    engine.dispose()


def test_idempotent_body_and_changed_body_conflict(replay, tmp_path):
    receipt, payload = saved_export(replay)
    client, _, engine, _ = harness(tmp_path)
    first = client.post(PATH, json=payload)
    info = (tmp_path / receipt).stat()
    assert first.json()["intake_status"] == "STORED"
    assert client.post(PATH, json={"status": "OK", "handoff": payload}).json()["intake_status"] == "ALREADY_STORED"
    altered = deepcopy(payload)
    altered["analyst_interpretation"] = dict(actor="AI", text="Different source interpretation.",
                                            evidence_ids=[payload["evidence"][0]["evidence_id"]])
    response = client.post(PATH, json=altered)
    assert response.status_code == 409 and response.json()["detail"]["reason"] == "stock_chart_handoff_conflict"
    assert (tmp_path / receipt).stat().st_ino == info.st_ino
    assert encoded(load_handoff_receipt(receipt, artifact_dir=tmp_path)["handoff"]) == encoded(payload)
    engine.dispose()


def test_security_master_conflict_with_existing_and_previously_resolved_receipt(replay, tmp_path):
    receipt, payload = saved_export(replay)
    client, _, engine, queries = harness(tmp_path)
    with Session(engine) as session:
        row = SecurityMaster(ticker="086450", company_name="Test only", exchange="NASDAQ",
                             canonical_security_id="test-1", canonical_company_id="test-company",
                             identity_provider="official_exchange_identity")
        session.add(row)
        session.commit()
    queries.clear()
    response = client.post(PATH, json=payload)
    assert response.status_code == 409
    assert response.json()["detail"]["reason"] == "security_master_identity_conflict"
    assert queries == ["SELECT"] and not list(tmp_path.iterdir())
    with Session(engine) as session:
        session.get(SecurityMaster, 1).exchange = "KOSDAQ"
        session.commit()
    queries.clear()
    response = client.post(PATH, json=payload)
    assert response.status_code == 200 and response.json()["identity_status"] == "RESOLVED"
    assert queries == ["SELECT"]
    original = (tmp_path / receipt).read_bytes()
    with Session(engine) as session:
        session.get(SecurityMaster, 1).canonical_security_id = "test-2"
        session.commit()
    queries.clear()
    lookup = {"receipt_reference": receipt, "analysis_as_of": replay["analysis_as_of"]}
    for response in (client.post(PATH, json=payload), client.get(PATH, params=lookup)):
        assert response.status_code == 409
        assert response.json()["detail"]["reason"] == "security_master_receipt_conflict"
    assert queries == ["SELECT", "SELECT"]
    assert (tmp_path / receipt).read_bytes() == original
    engine.dispose()


def test_research_path_cutoff_and_untrusted_outside_file(replay, tmp_path):
    store = tmp_path / "receipts"
    store.mkdir(mode=0o700)
    client, _, engine, _ = harness(store)
    receipt, payload = saved_export(replay, "005930")
    assert client.post(PATH, json=payload).status_code == 200
    outside = tmp_path / "outside.json"
    outside.write_text("unrelated evidence")
    (store / "alias.json").symlink_to(outside)
    for reference, reason in [
        ("../outside.json", "invalid_stock_chart_receipt_name"),
        ("alias.json", "research_artifact_unsafe_path"),
        ("absent.json", "stock_chart_receipt_not_found"),
    ]:
        r = client.get(PATH, params={"receipt_reference": reference, "analysis_as_of": replay["analysis_as_of"]})
        assert r.status_code in (404, 422) and r.json()["detail"]["reason"] == reason
    for cutoff, reason in [
        ("2026-11-12T10:00:00+00:00", "stock_chart_generated_after_research_cutoff"),
        ("2026-11-15T03:00:00", "research_cutoff_requires_timezone"),
    ]:
        r = client.get(PATH, params={"receipt_reference": receipt, "analysis_as_of": cutoff})
        assert r.status_code == 422 and r.json()["detail"]["reason"] == reason
    assert outside.read_text() == "unrelated evidence"
    engine.dispose()


def test_bad_archive_pin_is_rejected_instead_of_reporting_missing_company_evidence(replay, tmp_path):
    client, _, engine, _ = harness(tmp_path, archive=Path(replay["company_archive"]), sha="0" * 64)
    receipt, payload = saved_export(replay)
    assert client.post(PATH, json=payload).status_code == 200
    r = client.get(PATH, params={"receipt_reference": receipt, "analysis_as_of": replay["analysis_as_of"]})
    assert r.status_code == 503
    assert r.json()["detail"]["reason"] == "company_research_input_unavailable"
    assert load_handoff_receipt(receipt, artifact_dir=tmp_path)["handoff"] == payload
    engine.dispose()


def test_chart_and_reference_only_valuation_cannot_supply_direction():
    from app.services.dated_research_model import _output_binding

    day = "2026-11-06T00:00:00+00:00"
    ref, financial, dated_locator = "stock-chart:test", "test-finance", "test-late-valuation"
    view = dict(ticker="TEST", as_of=day, verified_mechanism_count=0,
                market_expectations={"source_evidence": []}, structural_risk={"occurred_risk_assertion": False},
                financial_observations=[{"role": "QUANTITATIVE_COMPARISON", "original_ref": financial}],
                valuation=[dict(source_locator=dated_locator, standalone_direction_grant=False,
                                original_fact={"retrieval_timestamp": "2026-11-07T00:00:00+00:00"})])
    binding = {"research_view_sha256": "test"}
    fact = dict(ref=financial, path="test", value=1, unit=None, period=day, basis="test")
    catalog = dict(refs={ref: {"kind": "external_stock_chart_reference"}, financial: {"kind": "financial"},
                         dated_locator: {"kind": "valuation_locator_not_owner"}},
                   numeric_facts=[fact], stock_chart={"analysis_as_of": day})
    output = dict(ticker="TEST", stage="BLIND", **_output_binding(view, binding, catalog),
                  thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS", what_changes_mind=["Test"],
                  uncertainty=["Test"], adjudication_change_reason="NOT_APPLICABLE_BLIND",
                  citations=[dict(axis="overall", **fact), dict(axis="newbuyer", **fact)],
                  NO_SEND=True, Strict_NATIVE_STAGE_READY=False)
    for axis, state in zip(AXES, ("BUY", "ATTRACTIVE", "REVIEW", "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN", "MIXED"),
                           strict=True):
        output[axis] = dict(state=state, confidence="LOW", statement="Synthetic", refs=[financial])
    for axis in ("overall", "newbuyer"):
        for refs in ([ref], [ref, dated_locator]):
            invalid = deepcopy(output)
            invalid[axis]["refs"] = refs
            with pytest.raises(ValueError, match="stock_chart_requires_independent_company_evidence:" + axis):
                validate_output(encoded(invalid), view=view, binding=binding, stage="BLIND", catalog=catalog)
        output[axis]["refs"].append(ref)
    assert validate_output(encoded(output), view=view, binding=binding, stage="BLIND", catalog=catalog)["NO_SEND"]
