import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from threading import Event

import httpx
import pytest

from app.services.dated_research_model import AXES, digest, encoded
from app.services.on_demand_research_sources import _dart_business_live, dated_input, official_identity, replay_financial
from app.services.stock_chart_saved_research import read_pinned, saved_ticker_research
from scripts.dated_research_dispatch import run_stages
from scripts.on_demand_research_execution import compile_plan, execute


@pytest.fixture(scope="module")
def evidence():
    return json.loads(Path(os.environ["TM_PLUGIN09_P1B_PINS"]).read_bytes())


def request_for(evidence, fixture_ticker, **changes):
    args = {**evidence["cases"][fixture_ticker], "run_id": "MODEL_P1B_CHECK"}
    if fixture_ticker != "086450":
        args["company_archive"] = evidence["archive"]
    else:
        args["catalog"] = evidence["catalog"]
    return {**args, **changes}


def approval(request, output):
    return dict(approved_plan_sha=digest(encoded(compile_plan(request, output=output))), accept_internal_cost=True)


def test_prior_model_c_readback_inherits_original_hash_citations_and_message(evidence, tmp_path):
    result = execute(request_for(evidence, "086450"), output=tmp_path)
    assert result["status"] == "READBACK"
    assert result["model_sha256"] == "6fe730f0e6ea0354cabce7d563e2bf357da431597168c17bbc2b05f65a2cb6e5"
    assert result["citation_count"] == 12 and result["saved_generation"] == "MODEL_C"
    assert all(label in result["no_send_message"] for label in ("HOLD", "WAIT", "HOLDABLE", "MIXED"))
    assert result["financial_http"] == result["model_invocations"] == 0
    assert not list(tmp_path.iterdir())


def test_dart_original_acquisition_consumes_financials_without_stock_or_registration(evidence, tmp_path):
    request = request_for(evidence, "086450", research_reference=None,
                          original_financial=evidence["original_financial"])
    source = replay_financial(request)
    view, binding = dated_input(request, source)
    assert view["ECONOMIC_REASONING_INPUT_READY"]
    assert view["issuer_ids"] == ["DART:00114808"]
    assert {row["original_fields"]["currency"] for row in view["financial_observations"]} == {"KRW"}
    assert len(view["financial_numeric_catalog"]) >= 2
    assert view["dated_price_structure"] is None and view["technical"]["coverage"] == "UNAVAILABLE"
    result = execute(request, output=tmp_path)
    assert result["status"] == "MODEL_NOT_RUN" and result["input_sha256"] == binding["research_view_sha256"]
    assert result["monitoring_registration"] == "NOT_EXECUTED"


@pytest.mark.parametrize("ticker", ["005930", "MU"])
def test_preserved_kr_and_us_input_without_a_model(ticker, evidence, tmp_path):
    result = execute(request_for(evidence, ticker), output=tmp_path)
    assert result["status"] == "MODEL_NOT_RUN"
    assert result["source_as_of"] == evidence["cases"][ticker]["analysis_as_of"]
    assert len(result["prompt_sha256"]) == 64
    assert result["plan"]["maximum_provider_physical_http"] == {}


def test_direct_stock_references_do_not_replace_thesis_structure(evidence, tmp_path):
    base = request_for(evidence, "MU", analysis_as_of=evidence["cases"]["086450"]["analysis_as_of"])
    with_stock = dict(base, stock_receipt=evidence["stock"]["MU"],
                      stock_receipt_dir=evidence["stock_receipt_dir"])
    expected = Path(evidence["stock_receipt_dir"]) / evidence["stock"]["MU"]
    original = expected.read_bytes()
    independent = execute(base, output=tmp_path)
    integrated = execute(with_stock, output=tmp_path)
    assert integrated["status"] == independent["status"] == "MODEL_NOT_RUN"
    assert integrated["input_sha256"] == independent["input_sha256"]
    assert integrated["prompt_sha256"] != independent["prompt_sha256"]
    assert expected.read_bytes() == original
    assert integrated["plan"]["stock_mcp_latest"] == 0


def test_new_subjects_present_provider_caps_and_cannot_run_when_unapproved(evidence, tmp_path):
    kr = request_for(evidence, "086450", ticker="000000", research_reference=None,
                     live_sources=["financials", "business", "valuation", "ohlcv"],
                     business_filing=evidence["dart_business"]["filing"])
    us = request_for(evidence, "MU", ticker="NOVEL", company_archive=None, issuer_type="foreign_private_issuer",
                     live_sources=["financials", "valuation", "ohlcv"])
    for args, caps in [(kr, {"OpenDART": 6, "DART public": 2, "Kiwoom": 51}),
                       (us, {"SEC": 14, "Finnhub": 2, "Kiwoom": 44}),
                       (dict(us, issuer_type="domestic_us"), {"SEC": 4, "Finnhub": 2, "Kiwoom": 44})]:
        planned = execute(args, output=tmp_path, source_runner=lambda *_: pytest.fail("unapproved financial call"),
                          model_runner=lambda *_, **__: pytest.fail("unapproved model call"))
        assert planned["status"] == "APPROVAL_REQUIRED"
        assert planned["plan"]["maximum_provider_physical_http"] == caps
        assert planned["plan"]["ohlcv_local_http"] == 4 and planned["plan"]["retry"] == 0
        assert planned["source_blocker"] == "OFFICIAL_IDENTITY_REQUIRED"
    assert not list(tmp_path.iterdir())


def test_exact_approval_and_official_identity_are_independent(evidence, tmp_path):
    args = request_for(evidence, "086450", research_reference=None, live_sources=["financials"],
                       official_identity=evidence["kr_official_identity"])
    identity, _ = official_identity(args)
    assert identity["canonical_security_id"] == "KOSDAQ:086450" and identity["corp_code"] == "00114808"
    assert compile_plan(args)["official_identity"]["issuer"] == "00114808"
    with pytest.raises(ValueError, match="official_security_scope"):
        compile_plan(dict(args, exchange="KOSPI"))
    with pytest.raises(ValueError, match="official_identity_after_cutoff"):
        official_identity(dict(args, analysis_as_of="2026-11-14T10:00:00+09:00"))
    with pytest.raises(ValueError, match="exact_approval"):
        execute(args, output=tmp_path, approved_plan_sha="a" * 64, accept_internal_cost=True)
    with pytest.raises(ValueError, match="exact_approval"):
        execute(args, output=tmp_path, approved_plan_sha=approval(args, tmp_path)["approved_plan_sha"])
    with pytest.raises(ValueError, match="exact_approval"):
        execute(args, output=tmp_path / "other", **approval(args, tmp_path))
    assert not list(tmp_path.iterdir())


def test_dart_business_body_reuses_exact_original_selector_and_two_receipts(evidence, tmp_path):
    request = request_for(evidence, "086450", research_reference=None, official_identity=evidence["kr_official_identity"],
                          analysis_as_of=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
                          business_filing=evidence["dart_business"]["filing"])
    security, _ = official_identity(request)
    seen = []

    def local_reader(message):
        seen.append(message.url.path)
        name = "index.body" if len(seen) == 1 else "business.body"
        raw = Path(evidence["dart_business"][name]["path"]).read_bytes()
        assert digest(raw) == evidence["dart_business"][name]["sha256"]
        return httpx.Response(200, headers={"content-type": "text/html;charset=utf-8"}, content=raw)

    data, calls, _ = asyncio.run(_dart_business_live(request, tmp_path, security, transport=httpx.MockTransport(local_reader)))
    assert seen == ["/dsaf001/main.do", "/report/viewer.do"] and calls == {"DART public": 2}
    source, = data["business"]
    assert source["source_sha256"] == evidence["dart_business"]["business.body"]["sha256"]
    assert source["as_of"] == "2026-08-14" and "II. 사업의 내용" in source["content"]["observed_excerpt"]


def test_ohlcv_dwm_and_thesis_sr_reuse_original_provider_bodies_and_shared_meter(evidence, tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import ohlcv_client, on_demand_research_sources as sources

    saved = evidence["technical_capture"]
    daily = read_pinned(saved["daily"]["receipt"])
    observed = datetime.fromisoformat(daily["observed_at"])
    request = request_for(evidence, "086450", research_reference=None, live_sources=["ohlcv"],
                          analysis_as_of=(observed + timedelta(seconds=1)).isoformat())

    class ReplayClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is not None
            return observed.astimezone(tz)

    checks = []
    def responder(call):
        if call.method == "OPTIONS":
            checks.append(("capability", None))
            return httpx.Response(200, json={"research_budget_protocol": "simple-research-budget-v1",
                                            "physical_max": 44, "retry": 0})
        assert call.url.path == "/ohlcv" and call.url.params["symbol"] == request["ticker"]
        period = call.url.params["periods"]
        receipt = read_pinned(saved[period]["receipt"])
        body = Path(saved[period]["body"]["path"]).read_bytes()
        assert digest(body) == saved[period]["body"]["sha256"]
        checks.append((period, int(call.headers["X-Research-Remaining-Max"])))
        return httpx.Response(200, content=body, headers={
            "X-Research-Budget-Protocol": "simple-research-budget-v1",
            "X-Research-Budget-Instance": receipt["budget_instance"],
            "X-Research-Physical-Count": str(receipt["physical_cumulative_count"]),
            "X-Research-Service-PID": str(daily["service_identity"]["pid"]),
        })

    client = ohlcv_client.OhlcvClient(transport=httpx.MockTransport(responder))
    monkeypatch.setattr(ohlcv_client, "OhlcvClient", lambda: client)
    monkeypatch.setattr(sources, "datetime", ReplayClock)
    data, count, calls, stage = asyncio.run(sources._technical_live(request, compile_plan(request), tmp_path, get_settings()))
    assert (count, calls, stage) == (13, 4, "AVAILABLE")
    assert checks == [("capability", None), ("daily", 44), ("weekly", 37), ("monthly", 33)]
    assert data["sr"]["as_of"] == "2026-11-12" and data["sr"]["current_price_qualified"] is False
    assert data["sr"]["SR"]["numeric_bindings"]


def replay_model(calls, *, invalid=False, entered=None, release=None):
    def invoke(directory, binary, prompt, schema, receipt):
        payload = json.loads(prompt.split(b"BOUND_RESEARCH_INPUT:\n", 1)[1])
        calls.append(payload)
        if entered is not None and payload["stage"] == "BLIND":
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release BLIND")
        facts = [fact for fact in payload["reference_catalog"]["numeric_facts"]
                 if payload["reference_catalog"]["refs"][fact["ref"]]["kind"] == "financial"][:2]
        refs = sorted({f["ref"] for f in facts})
        constants = {key: schema["properties"][key]["const"] for key in
                     ("ticker", "as_of", "input_digest", "NO_SEND", "Strict_NATIVE_STAGE_READY")}
        result = dict(constants, stage=payload["stage"], thesis_comparison="NOT_COMPARED_TO_REGISTERED_THESIS",
                      what_changes_mind=["Future filing"], uncertainty=["Research fixture"],
                      adjudication_change_reason="NOT_APPLICABLE_BLIND" if payload["stage"] == "BLIND" else "Same source",
                      citations=[dict(axis="overall", **fact) for fact in facts])
        states = ("CONDITIONAL", "WAIT", "REVIEW", "HYPOTHESIS", "UNKNOWN",
                  "POTENTIAL_EXPOSURE", "UNKNOWN", "UNKNOWN")
        result.update({axis: dict(state=state, confidence="LOW", statement="Offline fixture.", refs=refs)
                       for axis, state in zip(AXES, states, strict=True)})
        if invalid:
            result["citations"][0]["unit"] = "INVENTED_UNIT"
        raw = encoded(result)
        (directory / "response.json").write_bytes(raw)
        receipt["wrapper_invocations"] = 1
        return raw

    def run(prepared, *, destination, binary):
        return run_stages(prepared, destination=destination, binary=binary, invoke=invoke)
    return run


def _binary():
    path = Path("/usr/bin/true")
    return {"path": str(path), "sha256": digest(path.read_bytes())}


def test_dated_input_gate_and_atomic_catalog_readback_without_stock(evidence, tmp_path):
    request = request_for(evidence, "MU", model_binary=_binary())
    calls = []
    result = execute(request, output=tmp_path, **approval(request, tmp_path), model_runner=replay_model(calls))
    assert result["status"] == "ACCEPTED_RESEARCH" and result["financial_http"] == 0
    assert [row["stage"] for row in calls] == ["BLIND", "ADJUDICATION"]
    assert calls[0]["accepted_blind"] is None and calls[1]["accepted_blind"]["stage"] == "BLIND"
    assert calls[0]["reference_catalog"] == calls[1]["reference_catalog"]
    found = saved_ticker_research(read_pinned(result["catalog"]), ticker=request["ticker"], research_reference=request["run_id"])
    assert found["status"] == "RESEARCH_RESULT_READY" and found["stock"] is None
    assert found["NO_SEND"] and len(found["original_model"]["citations"]) == 2
    readback = execute(request, output=tmp_path, **approval(request, tmp_path),
                       model_runner=lambda *_, **__: pytest.fail("duplicate model call"))
    assert readback["status"] == "READBACK" and readback["previous_status"] == "ACCEPTED_RESEARCH"
    assert readback["model_invocations"] == 0 and readback["previous_model_invocations"] == 2


def test_selected_source_feeds_the_existing_runner_and_keeps_other_axes_unavailable(evidence, tmp_path, monkeypatch):
    from app.config import get_settings
    from app.services import on_demand_research_sources as sources

    request = request_for(evidence, "086450", research_reference=None, live_sources=["financials"],
        official_identity=evidence["kr_official_identity"], model_binary=_binary(),
        analysis_as_of=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat())
    observed = []

    async def financial_scoped(subject, plan, root, settings, security):
        observed.append((subject["ticker"], plan["maximum_provider_physical_http"], security["canonical_security_id"]))
        data = replay_financial(dict(subject, original_financial=evidence["original_financial"]))
        return data, {"OpenDART": 0}, data["financial_projection_sha256"]

    monkeypatch.setattr(get_settings(), "opendart_api_key", "offline-placeholder")
    monkeypatch.setattr(sources, "_financial_live", financial_scoped)
    invocations = []
    result = execute(request, output=tmp_path, **approval(request, tmp_path), model_runner=replay_model(invocations))
    assert observed == [("086450", {"OpenDART": 6}, "KOSDAQ:086450")]
    assert result["status"] == "ACCEPTED_RESEARCH"
    assert result["source_receipt"]["source_status"] == {"financials": "AVAILABLE"}
    assert result["financial_http"] == 0 and not result["source_receipt"]["physical_count_unconfirmed"]
    assert not invocations[0]["evidence"]["valuation"]
    assert invocations[0]["evidence"]["dated_price_structure"] is None


def test_concurrent_generation_claim_and_invalid_blind_never_publish(evidence, tmp_path):
    request = request_for(evidence, "005930", model_binary=_binary())
    approved = approval(request, tmp_path)
    entered, release, calls = Event(), Event(), []
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute, request, output=tmp_path, **approved,
                            model_runner=replay_model(calls, invalid=True, entered=entered, release=release))
        try:
            assert entered.wait(10)
            second = execute(request, output=tmp_path, **approved,
                             model_runner=lambda *_, **__: pytest.fail("duplicate generation model call"))
            assert second["status"] == "GENERATION_ALREADY_CLAIMED"
        finally:
            release.set()
        result = first.result(timeout=10)
    assert result["status"] == "MODEL_NOT_ACCEPTED"
    assert len(calls) == 1 and result["model"]["stages"][0]["failure"] == "numeric_value_unit_period_basis_mismatch"
    assert not (tmp_path / request["run_id"] / "CATALOG.json").exists()
