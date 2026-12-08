import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.services.dated_research_model import digest, encoded
from app.services import on_demand_research_sources as sources
from app.services.vnext_public_capture import target_session
from scripts import on_demand_research_execution as execution


@pytest.fixture(scope="module")
def evidence():
    return json.loads(Path(os.environ["TM_PLUGIN_PILOT_PINS"]).read_bytes())


def window(market, *, cutoff=None):
    cutoff = cutoff or (datetime.now(timezone.utc) + timedelta(minutes=20))
    session, _ = target_session(market, cutoff)
    return dict(analysis_as_of=cutoff.isoformat(), execution_window=dict(
        starts_at=(cutoff - timedelta(minutes=25)).isoformat(),
        ends_at=(cutoff + timedelta(minutes=30)).isoformat(), completed_session=str(session)))


def korean(evidence, ticker="016360", issuer="00104856"):
    return dict(ticker=ticker, market="kr", exchange="KOSPI" if ticker == "016360" else "KOSDAQ",
                run_id="MODEL_PILOT_FIXTURE", expected_issuer=issuer, **window("kr"),
                retained_dart_issuer_map=evidence["dart_issuer_map"],
                live_sources=["financials", "business", "valuation", "ohlcv"],
                business_from_selected_filing=True, ohlcv_maximum_physical=24)


def test_retained_corporate_map_limits_profile_to_one_without_live_dispatch(evidence, tmp_path):
    args = korean(evidence)
    company = sources.retained_dart_issuer(args)
    assert (company.stock_code, company.corp_code, company.corp_name) == ("016360", "00104856", "삼성증권")
    plan = execution.compile_plan(args, output=tmp_path)
    assert plan["official_identity"]["status"] == "PROFILE_PENDING"
    assert plan["identity_collection_in_this_run"] == 1
    assert plan["maximum_provider_physical_http"] == {"OpenDART": 7, "DART public": 2, "Kiwoom": 31}
    out = execution.execute(args, output=tmp_path, source_runner=lambda *_: pytest.fail("external dispatch"))
    assert out["status"] == "APPROVAL_REQUIRED" and not list(tmp_path.iterdir())
    with pytest.raises(ValueError, match="exact_listing_issuer"):
        execution.compile_plan(dict(args, expected_issuer="99999999"))


def test_existing_owner_profile_endpoint_capture_and_exact_reuse(evidence, tmp_path, monkeypatch):
    args = korean(evidence, "086450", "00114808")
    plan = execution.compile_plan(args, output=tmp_path)
    old_profile = Path(evidence["dart_profile"]["path"]).read_bytes()
    assert digest(old_profile) == evidence["dart_profile"]["sha256"]
    actual = []

    def respond(req):
        assert req.method == "GET" and req.url.path == "/api/company.json"
        assert req.url.params["corp_code"] == "00114808"
        actual.append(req.url.path)
        return httpx.Response(200, content=old_profile)

    async def capture(request, approved, root, *, api_key):
        return await sources.capture_dart_identity(request, approved, root, api_key=api_key,
                                                   inner=httpx.MockTransport(respond))

    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "opendart_api_key", "offline-test-key")
    sha = digest(encoded(plan))
    first = execution._identity_result(args, plan, sha, runner=capture)
    second = execution._identity_result(args, plan, sha, runner=capture)
    assert actual == ["/api/company.json"] and first == second
    assert first["status"] == "OFFICIAL_IDENTITY_CAPTURED" and first["physical_http"] == 1
    assert first["identity"]["sha256"] == evidence["dart_profile"]["sha256"]


def test_window_checks_instant_and_freezes_completed_session(evidence):
    args = korean(evidence)
    window_data = args["execution_window"].copy()
    window_data["starts_at"] = datetime.fromisoformat(window_data["starts_at"]).astimezone(sources.SEOUL).isoformat()
    valid = execution.compile_plan(dict(args, execution_window=window_data))
    execution._require_open_window(valid)
    with pytest.raises(ValueError, match="completed_session_mismatch"):
        execution.compile_plan(dict(args, execution_window={**window_data, "completed_session": "2099-01-01"}))
    expired = execution.compile_plan(dict(args, **window(
        "kr", cutoff=datetime.now(timezone.utc) - timedelta(seconds=1))))
    with pytest.raises(ValueError, match="source_window_closed"):
        execution._require_open_window(expired)


def test_lane_mismatch_stops_after_daily_and_before_further_periods(evidence, tmp_path, monkeypatch):
    from app.services import ohlcv_client

    args = korean(evidence)
    plan = execution.compile_plan(args)
    seen = []

    async def daily(**kwargs):
        seen.append(kwargs["physical_remaining"])
        return [], {"physical_cumulative_count": 2, "budget_instance": "same-budget", "service_identity": {"pid": 321}}

    client = SimpleNamespace(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={
        "research_budget_protocol": "simple-research-budget-v1", "physical_max": 44, "retry": 0})),
                             fetch_dated_daily_research=daily)
    monkeypatch.setattr(ohlcv_client, "OhlcvClient", lambda: client)
    values = iter([100, 101])
    lane = SimpleNamespace(_state=lambda: {"sequence": next(values)})
    settings = SimpleNamespace(ohlcv_base_url="http://127.0.0.1:8765", ohlcv_api_key=None, action_api_key=None)
    result = asyncio.run(sources._technical_live(args, plan, tmp_path, settings, lane=lane, expected_lane_sequence=100))
    assert seen == [24] and result == ({}, None, 2, "TECHNICAL_CAP_RECEIPT_OR_EVIDENCE_UNAVAILABLE")
    moved_lane = SimpleNamespace(_state=lambda: {"sequence": 101})
    result = asyncio.run(sources._technical_live(args, plan, tmp_path, settings, lane=moved_lane, expected_lane_sequence=100))
    assert seen == [24] and result == ({}, None, None, "TECHNICAL_CAP_RECEIPT_OR_EVIDENCE_UNAVAILABLE")


def test_unconfirmed_meter_never_dispatches_model(tmp_path):
    async def source(*args):
        return None, {"financial_http": None, "physical_count_unconfirmed": ["Kiwoom/OHLCV"]}
    result = {}
    outcome = execution._run_claimed({}, {"live_sources": ["ohlcv"]}, tmp_path, None, None, None,
        result, source, lambda *_: pytest.fail("uncertain costs led to a model launch"))
    assert outcome["status"] == "PARTIAL_PHYSICAL_METER_UNCONFIRMED"
    assert json.loads((tmp_path / "RESULT.json").read_bytes()) == outcome


def test_model_exception_leaves_one_terminal_receipt_and_no_replay(evidence, tmp_path):
    binary = Path("/usr/bin/true")
    args = dict(evidence["saved_us"], run_id="MODEL_PILOT_FIXTURE", company_archive=evidence["archive"],
                model_binary=dict(path=str(binary), sha256=digest(binary.read_bytes())))
    plan = execution.compile_plan(args, output=tmp_path)
    kwargs = dict(output=tmp_path, approved_plan_sha=digest(encoded(plan)), accept_internal_cost=True)
    counter = []

    def fails(*args, **kwargs):
        counter.append("mock")
        raise RuntimeError("test_native_failure")

    result = execution.execute(args, **kwargs, model_runner=fails)
    assert result["status"] == "MODEL_FAILED" and result["model_invocations"] is None
    again = execution.execute(args, **kwargs, model_runner=fails)
    assert again["status"] == "READBACK" and again["previous_status"] == "MODEL_FAILED"
    assert counter == ["mock"] and not (tmp_path / plan["run_id"] / "CATALOG.json").exists()
