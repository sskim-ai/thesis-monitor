"""Only simulated transport and a verified, optional retained error body."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.jobs import production_kis_worker, unified_market_snapshot
from app.services.kis_shared_token import KisSharedTokenStore, TOKEN_EXPIRED, expired_response, expiry
from app.services.production_source_transport import acquire_kis_worker
from app.services.unified_snapshot_contract import digest
from scripts import kis_estimate_capability_probe as estimate
from scripts import kr8_kis_integration as kis
from tests.test_kis_night_collection import MockWire, PROBE_CLOCK, collect, plan_at


ISSUED = "synthetic-memory-only-bearer"
CACHED = "fake-previous-cache-bearer"
CREDS = estimate.Credentials("synthetic-application-key", "synthetic-secret-binding")
BINDING = CREDS.app_key, CREDS.app_secret
AT = PROBE_CLOCK.astimezone(timezone.utc)


class Clock:
    def __init__(self, monkeypatch, at=AT):
        self.at, self.tick = at, 1000
        self.sleeps = []
        clock = self

        class DateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.at.astimezone(tz) if tz else clock.at.replace(tzinfo=None)

        monkeypatch.setattr(estimate, "datetime", DateTime)
        fake_time = SimpleNamespace(monotonic=lambda: self.tick, sleep=self.sleep)
        monkeypatch.setattr(estimate, "time", fake_time)
        monkeypatch.setattr(kis, "time", fake_time)

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.tick += seconds
        self.at += timedelta(seconds=seconds)


def read(path):
    return json.loads(path.read_bytes())


def cache_until(store, now, until, *, token=CACHED, age=120):
    assert store.remember(token, BINDING, {"expires_in": until+age}, now-timedelta(seconds=age))


@pytest.mark.parametrize("remaining,expected", [(35, "issue"), (121, "reuse"), (-1, "issue"), (120, "issue")])
def test_worker_auth_only_reuses_through_deadline_and_margin(tmp_path, monkeypatch, remaining, expected):
    clock = Clock(monkeypatch)
    store = KisSharedTokenStore(tmp_path/"cache")
    cache_until(store, clock.at, remaining)
    out = tmp_path/"out"
    out.mkdir()
    events = []

    def auth(request):
        events.append(("tokenP", clock.at))
        assert request.method == "POST" and request.url.path == estimate.AUTH_PATH
        return httpx.Response(200, json={"access_token": ISSUED, "expires_in": 3600})

    with httpx.Client(transport=httpx.MockTransport(auth)) as client:
        probe = kis.FreshProbe(out, CREDS, client, plan={})
        probe.shared_token_store = store
        probe.auth_guard = lambda: events.append(("guard", clock.at))
        probe.authenticate(deadline=clock.tick+90)
        assert probe.token == (ISSUED if expected == "issue" else CACHED)
        assert probe.auth_count == (expected == "issue")
        assert [row[0] for row in events] == (["guard", "tokenP"] if expected == "issue" else [])
    assert not clock.sleeps
    assert store.delay(BINDING, clock.at) == (60 if expected == "issue" else 0)
    assert all(secret not in str(read(out/"auth-receipt.json")) for secret in (*BINDING, CACHED, ISSUED))


@pytest.mark.parametrize("window,can_issue", [(80, True), (40, False)])
def test_issue_interval_uses_real_clock_and_cannot_overrun_deadline(tmp_path, monkeypatch, window, can_issue):
    clock = Clock(monkeypatch)
    old = clock.at
    store = KisSharedTokenStore(tmp_path/"cache")
    cache_until(store, old, 35, age=10)
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(clock.at) or
        httpx.Response(200, json={"access_token": ISSUED, "expires_in": 3600}))) as client:
        probe = estimate.Probe(tmp_path, CREDS, client)
        probe.shared_token_store = store
        if can_issue:
            probe.authenticate(deadline=clock.tick+window)
            assert clock.sleeps == [50]
            assert calls == [old+timedelta(seconds=50)]
        else:
            with pytest.raises(estimate.ProbeStop, match="KIS_TOKEN_ISSUANCE_SPACING"):
                probe.authenticate(deadline=clock.tick+window)
            assert not calls and not clock.sleeps
            assert store.delay(BINDING, old) == 50 and store.valid(BINDING, old) == CACHED


@pytest.mark.parametrize("status,life", [(500, {}), (200, {}), (200, {"expires_in": 10})])
def test_token_p_does_not_invent_lifetime_or_issue_again(tmp_path, monkeypatch, status, life):
    clock = Clock(monkeypatch)
    store = KisSharedTokenStore(tmp_path/"cache")
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r.url.path) or
        httpx.Response(status, json=dict(access_token=ISSUED, **life)))) as client:
        probe = estimate.Probe(tmp_path, CREDS, client)
        probe.shared_token_store = store
        if status == 200:
            probe.authenticate(deadline=clock.tick+90)
            assert probe.token == ISSUED
        else:
            with pytest.raises(estimate.ProbeStop, match="AUTH_FAILURE"):
                probe.authenticate(deadline=clock.tick+90)
        with pytest.raises(estimate.ProbeStop, match="AUTH_BUDGET_EXCEEDED"):
            probe.authenticate(deadline=clock.tick+90)
    assert calls == [estimate.AUTH_PATH] and store.valid(BINDING, clock.at) is None


def test_provider_earliest_expiry_and_match_only_invalidation(tmp_path):
    store = KisSharedTokenStore(tmp_path/"cache")
    payload = {"expires_in": 600, "access_token_token_expired": (AT+timedelta(seconds=125)).isoformat()}
    assert expiry(payload, AT) == AT + timedelta(seconds=125)
    assert store.remember(CACHED, BINDING, payload, AT)
    assert store.valid(BINDING, AT+timedelta(seconds=94)) == CACHED
    assert store.valid(BINDING, AT+timedelta(seconds=95)) is None
    store.invalidate(BINDING, ISSUED)
    assert store.valid(BINDING, AT) == CACHED
    store.invalidate(BINDING, CACHED)
    assert store.valid(BINDING, AT) is None and store.delay(BINDING, AT) == 60
    assert expired_response(401, b'{}') and not expired_response(403, b'{}')


def test_no_shared_settings_leave_existing_auth_unchanged(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r.url.path) or
        httpx.Response(200, json={"access_token": ISSUED}))) as client:
        probe = kis.FreshProbe(tmp_path, CREDS, client, plan={})
        probe.authenticate(deadline=clock.tick+90)
        assert probe.token == ISSUED and probe.auth_count == 1
    assert calls == [estimate.AUTH_PATH]


@pytest.mark.parametrize("cutoff,expires_in,expect_issue", [(90, 35, True), (90, 360, False), (0, 35, False)])
def test_night_slot_horizon_and_cache_only_then_worker(tmp_path, monkeypatch, cutoff, expires_in, expect_issue):
    quotes, cache = tmp_path/"quotes", KisSharedTokenStore(tmp_path/"token-cache")
    wire = MockWire()
    cache_until(cache, wire.now, expires_in, token=ISSUED)
    if cutoff:
        plan = plan_at(quotes)  # Shared production plans freeze an existing auth slot.
        result = asyncio.run(collect(quotes, wire, plan, seconds=cutoff, token_store=cache))
        assert [r["slot"] for r in wire.calls].count("auth") == int(expect_issue)
        assert result["coverage"]["auth"] == ("AUTHENTICATED_PRIVATE_CACHE" if expect_issue else "REUSED_VALID_TOKEN")
        assert len(result["observations"]) == 2
    else:
        asyncio.run(collect(quotes, wire, plan_at(quotes)))
        subsequent = MockWire(at=wire.clock()+timedelta(minutes=1))
        plan = plan_at(quotes, at=subsequent.clock())
        assert not plan.slots
        result = asyncio.run(collect(quotes, subsequent, plan, token_store=cache))
        assert result["physical_http"] == 0 and not subsequent.calls
        assert len(result["observations"]) == 2
        return
    clock = Clock(monkeypatch, wire.clock().astimezone(timezone.utc))
    out = tmp_path/"worker"
    out.mkdir()
    with httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("duplicate auth"))) as client:
        probe = kis.FreshProbe(out, CREDS, client, plan={})
        probe.shared_token_store = cache
        probe.authenticate(deadline=clock.tick+90)
        assert probe.auth_count == 0 and probe.token == ISSUED


@pytest.mark.parametrize("auth_frozen", [True, False])
def test_night_does_not_add_auth_or_dispatch_at_cutoff(tmp_path, auth_frozen):
    quotes = tmp_path/"quotes"
    cache = KisSharedTokenStore(tmp_path/"token-cache")
    wire = MockWire()
    cache_until(cache, wire.now, 35, age=10)  # A 50s spacing gap remains.
    plan = plan_at(quotes)
    if not auth_frozen:
        plan = replace(plan, slots=tuple(slot for slot in plan.slots if slot != "auth"))
    result = asyncio.run(collect(quotes, wire, plan, seconds=45, token_store=cache))
    assert [row["slot"] for row in wire.calls] == ["master"]
    assert result["physical_http"] == 1 and not result["observations"]
    if auth_frozen:
        assert result["coverage"]["auth"] == "NOT_DISPATCHED_DEADLINE"
    else:
        assert result["coverage"]["KOSPI200:D"] == "KIS_NIGHT_AUTH_UNAVAILABLE"


def test_worker_passes_existing_guard_deadline(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    plan = {"period": "existing"}
    frozen = tmp_path/"production-frozen-source-plan.json"
    frozen.write_text("{}")
    (tmp_path/"kis-plan.json").write_text(json.dumps(plan))
    (tmp_path/"acquisition-outcome.json").write_text("{}")
    monkeypatch.setattr(production_kis_worker, "_source_plan", lambda f: SimpleNamespace(kis_plan_sha256=digest(plan)))
    monkeypatch.setattr(production_kis_worker, "current_inventories", lambda *args: {})
    monkeypatch.setattr(production_kis_worker, "time", SimpleNamespace(monotonic=lambda: clock.tick))

    def acquire(_root, **kw):
        assert kw["shared_token_deadline"] == clock.tick + 95
        kw["guard"]()
        clock.sleep(95)
        with pytest.raises(ValueError, match="production_kis_worker_deadline_or_plan_drift"):
            kw["guard"]()
        return "mocked"

    monkeypatch.setattr(kis, "acquire", acquire)
    assert production_kis_worker.run(dict(contract="production-kis-worker-authorization-v1",
        root=str(tmp_path), frozen_sha256=sha256(frozen.read_bytes()).hexdigest(), plan_sha256=digest(plan),
        seconds_remaining=95, credentials=dict(app_key=CREDS.app_key, app_secret=CREDS.app_secret),
        kis_shared_token_cache_dir=str(tmp_path/"cache"))) == "mocked"


@pytest.fixture
def preserved_expiry():
    original = os.environ.get("TM_TEST_KIS_EXPIRED_RESPONSE_FILE")
    if not original:
        pytest.skip("retained response not provided")
    body = Path(original).read_bytes()
    assert len(body) == 79 and sha256(body).hexdigest() == (
        "c8e80f7ee188523b4b922493c35102a66de0ee757a7cb44e995b742c01abc016")
    return body


@pytest.mark.parametrize("case,status,terminal", [("retained",500,"TRANSPORT_FAILURE"),
    ("generic",500,"TRANSPORT_FAILURE"), ("generic",403,"TRANSPORT_FAILURE"), ("generic",429,"KIS_RATE_LIMIT_GAP"),
    ("short_cache",500,"TRANSPORT_FAILURE"), ("retained_200",200,"PROVIDER_RETURN_ERROR"),
    ("business_200",200,"TRANSPORT_FAILURE")])
def test_real_worker_fetch_preserves_body_and_only_attributes_explicit_expiry(
        tmp_path, monkeypatch, request, case, status, terminal):
    retained = case.startswith("retained")
    payload = request.getfixturevalue("preserved_expiry") if retained else b'{"rt_cd":"1"}'
    clock = Clock(monkeypatch)
    store = KisSharedTokenStore(tmp_path/"cache")
    renew = case == "short_cache"
    cache_until(store, AT, 35 if renew else 3600)
    symbols = ("000660", "005490", "005930", "010120", "012450", "047810", "086280")
    routes = []
    route = dict(subject="000660", variant="merger_split", path="/uapi/domestic-stock/v1/ksdinfo/merger-split",
                 tr_id="HHKDB669104C0", params={})
    following = dict(route, variant="rev_split", path="/uapi/domestic-stock/v1/ksdinfo/rights")
    action_requests = [route, following] if status == 200 else [route]
    monkeypatch.setattr(kis, "_subjects", lambda plan: symbols)
    monkeypatch.setattr(kis, "semantic_inputs", lambda *a: dict.fromkeys(("docs","controls","scale","price_docs","action_docs")))
    monkeypatch.setattr(kis, "qualify_estimates", lambda *a, **kw: [
        dict(security_code=t, eps=dict(security_code=t,state="KIS_FY1_EPS_ESTIMATE_SNAPSHOT",security={"standard_code": t}))
        for t in symbols])
    monkeypatch.setattr(kis, "action_plan", lambda *a, **kw: dict(
        contract="selected-original-exact-action-plan-v1", requests=action_requests, maximum_data_calls=len(action_requests),
        maximum_continuation_calls=0))
    monkeypatch.setattr(kis.price, "eps_receipt", lambda e: 1)
    monkeypatch.setattr(kis.price, "price_receipt", lambda *a: {})
    monkeypatch.setattr(kis.price, "calendar_receipt", lambda _: {"latest_completed_session":"2026-12-17"})
    monkeypatch.setattr(kis.FreshProbe, "disk_guard", lambda self: None)
    monkeypatch.setattr(kis.FreshActions, "disk_guard", lambda self: None)

    def wire(self, http_request):
        routes.append(http_request.url.path)
        if http_request.url.path == estimate.AUTH_PATH:
            assert renew and http_request.method == "POST" and routes == [estimate.AUTH_PATH]
            return httpx.Response(200, json={"access_token":ISSUED, "expires_in":3600})
        assert http_request.method == "GET"
        assert http_request.headers["authorization"] == "Bearer " + (ISSUED if renew else CACHED)
        if http_request.url.path == route["path"]:
            return httpx.Response(status, content=payload)
        if http_request.url.path == following["path"]:
            return httpx.Response(500, json={"rt_cd":"1"})
        return httpx.Response(200, json={"rt_cd":"0"}, headers={"tr_cont":"E"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", wire)
    root = tmp_path/"kis"
    plan = dict(contract=kis.CONTRACT, static_hashes={}, receipt_sha256="a"*64,
        action_continuation_max=0, securities={t:{} for t in symbols},
        calendar={"latest_completed_session":"2026-12-17"})
    result = kis.acquire(root, plan=plan, credentials=CREDS, inventories={}, static=tmp_path,
        guard=lambda:None, shared_token_store=store, shared_token_deadline=clock.tick+180)
    action = root/"actions/action/000660"
    continued = case == "business_200"
    assert routes[-1] == (following["path"] if continued else route["path"])
    assert len(routes) == 22 + int(renew) + int(continued)
    assert (action/"merger_split-1.body").read_bytes() == payload
    receipt = read(action/"merger_split-1-receipt.json")
    assert (receipt["http_status"],receipt["raw_sha256"]) == (status,sha256(payload).hexdigest())
    final = read(root/"terminal.json")
    counters = read(root/"counters.json")
    assert (counters["authentication"], counters["total_data"], counters["retries"]) == (int(renew), 22+int(continued), 0)
    assert final["state"] == terminal
    if retained:
        assert receipt["msg_cd"] == "EGW00123" and receipt["state"] == "SOURCE_INCOMPLETE"
        assert result == final["failure_code"] == TOKEN_EXPIRED and store.valid(BINDING, clock.at) is None
    else:
        assert result == terminal and "failure_code" not in final
        assert store.valid(BINDING, clock.at) == (ISSUED if renew else CACHED)
        if continued:
            assert receipt["state"] == "SOURCE_INCOMPLETE"


def test_bounded_parent_and_regular_diagnostic(tmp_path, monkeypatch):
    (tmp_path/"production-frozen-source-plan.json").write_text("{}")
    class Worker:
        returncode = 1
        async def communicate(self, _frame):
            return b'{"terminal":"KIS_TOKEN_EXPIRED"}', b"synthetic-private-stderr"
    async def launch(*a, **kw):
        return Worker()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(ValueError, match="^production_kis_token_expired$"):
        try:
            asyncio.run(acquire_kis_worker(root=tmp_path, frozen={"generation_id":"synthetic"}, plan={},
                credentials={"kis": BINDING}, remaining=1))
        except ValueError as error:
            unified_market_snapshot._record_local_failure(tmp_path, error, config=SimpleNamespace(
                market="kr", code_commit="b"*40), session="2026-12-17")
            raise
    exit = read(tmp_path/"kis-worker-exit.json")
    diag = read(tmp_path/"failure-diagnostic.json")
    assert exit["status"] == "FAIL" and exit["failure_code"] == TOKEN_EXPIRED
    assert diag["stable_error_code"] == "production_kis_token_expired"
    assert b"synthetic-private-stderr" not in (tmp_path/"kis-worker-exit.json").read_bytes()
