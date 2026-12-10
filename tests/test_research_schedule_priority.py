from datetime import datetime, timedelta

import pytest

from app.services.common_research_policy import STANDING_IDENTITY_SECONDS, standing_deadline
from app.services.research_schedule_priority import DEFAULT_RESERVATION_SECONDS, protected_boundary
from app.services.unified_run_artifacts import durable_json
from scripts import research_execution_request as approval
from scripts import research_job_worker as worker
from test_research_worker_queue import queue_clock as _queue_clock, request_fixture as _request_fixture


queue_clock = _queue_clock
request_fixture = _request_fixture


def _time(value):
    return datetime.fromisoformat(value)


def _regular(**extra):
    return dict(timezone="Asia/Seoul", weekdays=[1, 2, 3, 4, 5], hour=8, minute=10,
                kind="regular", market="us", **extra)


def _boundary(row, now, *, hours=6):
    now = _time(now) if isinstance(now, str) else now
    end = now + timedelta(hours=hours)
    return protected_boundary({"protected_calendar": [row]}, starts=now, ends=end)


@pytest.mark.parametrize("delta", [-1, 0, 1, 5, 900])
def test_due_regular_keeps_priority_across_scheduled_instant(delta):
    # Reproduces the 08:10:01 admission / 08:10:05 launch ordering.
    now = _time("2026-12-04T08:10:00+09:00") + timedelta(seconds=delta)
    with pytest.raises(ValueError, match="protected_window_insufficient"):
        standing_deadline({"protected_calendar": [_regular()]}, starts=now,
            cutoff=now + timedelta(seconds=90), market="us", maximum_model_attempts=10)


def test_legacy_rows_gain_full_campaign_reservation_and_expire():
    row = {key: value for key, value in _regular().items() if key not in {"kind", "market"}}
    due = _time("2026-12-04T08:10:00+09:00")
    assert _boundary(row, due + timedelta(seconds=1)) == due + timedelta(seconds=1)
    ended = due + timedelta(seconds=DEFAULT_RESERVATION_SECONDS)
    assert _boundary(row, ended) == ended + timedelta(hours=6)


@pytest.mark.parametrize("status", [
    "RENDER_VERIFIED_NO_SEND", "RENDER_VERIFIED_PARTIAL_NO_SEND", "STOPPED_NO_SEND", "FAILED_NO_SEND",
])
def test_current_regular_terminal_releases_this_occurrence(tmp_path, status):
    directory = tmp_path / "us-2026-12-03"
    directory.mkdir()
    durable_json(directory / "intent.json", dict(market="us", session="2026-12-03", normal_messages_sent=False))
    durable_json(directory / "terminal.json", dict(status=status, normal_messages_sent=False))
    now = _time("2026-12-04T08:20:00+09:00")
    row = _regular(run_root=str(tmp_path))
    assert _boundary(row, now) == now + timedelta(hours=6)
    # The same old receipt cannot release the following session's reservation.
    tomorrow = now + timedelta(days=1)
    assert _boundary(row, tomorrow) == tomorrow


@pytest.mark.parametrize("issue", ["missing_terminal", "malformed", "wrong_session", "one_shot", "running", "no_run"])
def test_unclosed_or_unbound_receipts_are_bounded_not_early_release(tmp_path, issue):
    directory = tmp_path / "us-2026-12-03"
    directory.mkdir()
    intent = dict(market="us", session="2026-12-03", normal_messages_sent=False)
    if issue == "wrong_session":
        intent["session"] = "2026-12-02"
    if issue == "one_shot":
        intent["one_shot_tag"] = "independent-catch-up"
    durable_json(directory / "intent.json", intent)
    if issue != "missing_terminal":
        terminal = dict(status={"running": "RUNNING", "no_run": "NO_RUN"}.get(issue, "RENDER_VERIFIED_NO_SEND"),
                        normal_messages_sent=False)
        durable_json(directory / "terminal.json", terminal)
        if issue == "malformed":
            (directory / "terminal.json").write_text("not JSON")
    row = _regular(run_root=str(tmp_path))
    now = _time("2026-12-04T08:20:00+09:00")
    assert _boundary(row, now) == now
    expired = _time("2026-12-04T12:40:01+09:00")
    assert _boundary(row, expired) == expired + timedelta(hours=6)


def test_holiday_is_resolved_by_existing_market_calendar():
    # US Thanksgiving is closed; the next KST morning has no regular session.
    now = _time("2026-11-27T08:10:01+09:00")
    assert _boundary(_regular(), now) == now + timedelta(hours=6)
    preopen = dict(timezone="America/New_York", weekdays=[0, 1, 2, 3, 4], hour=8, minute=30,
                   kind="preopen", market="us", reservation_seconds=1800)
    closed = _time("2026-11-26T08:30:01-05:00")
    assert _boundary(preopen, closed) == closed + timedelta(hours=6)


@pytest.mark.parametrize("due", ["2026-07-07T12:30:00+00:00", "2026-12-04T13:30:00+00:00"])
def test_new_york_preopen_follows_dst_and_actual_duration(due):
    row = dict(timezone="America/New_York", weekdays=[0, 1, 2, 3, 4], hour=8, minute=30,
               kind="preopen", market="us", reservation_seconds=1800)
    starts = _time(due)
    assert _boundary(row, starts + timedelta(seconds=1)) == starts + timedelta(seconds=1)
    end = starts + timedelta(minutes=30)
    assert _boundary(row, end) == end + timedelta(hours=6)


@pytest.mark.parametrize("market,zone,hour,due", [
    ("kr", "Asia/Seoul", 7, "2026-12-11T07:30:00+09:00"),
    ("us", "America/New_York", 8, "2026-07-07T12:30:00+00:00"),
    ("us", "America/New_York", 8, "2026-12-04T13:30:00+00:00"),
])
def test_preopen_five_minute_lead_and_trailing_protection(market, zone, hour, due):
    row = dict(timezone=zone, weekdays=[0, 1, 2, 3, 4], hour=hour, minute=30,
               kind="preopen", market=market, reservation_seconds=300, reservation_lead_seconds=300)
    trigger = _time(due)
    begin, finish = trigger - timedelta(minutes=5), trigger + timedelta(minutes=5)
    second = timedelta(seconds=1)
    assert _boundary(row, begin - second) == begin
    for now in (begin, trigger - second, trigger, finish - second):
        assert _boundary(row, now) == now
    assert _boundary(row, finish) == finish + timedelta(hours=6)


def test_preopen_lead_does_not_reserve_market_holiday():
    row = dict(timezone="America/New_York", weekdays=[0, 1, 2, 3, 4], hour=8, minute=30,
               kind="preopen", market="us", reservation_seconds=300, reservation_lead_seconds=300)
    closed = _time("2026-11-26T08:25:00-05:00")
    assert _boundary(row, closed) == closed + timedelta(hours=6)


@pytest.mark.parametrize("lead", [-1, True, 300.0, "300", 86400])
def test_invalid_preopen_lead_rejected(lead):
    row = dict(_regular(), kind="preopen", reservation_seconds=300, reservation_lead_seconds=lead)
    with pytest.raises(ValueError, match="protected_calendar_invalid"):
        _boundary(row, "2026-12-04T08:10:01+09:00")


@pytest.mark.parametrize("kind", [None, "regular", "stock_screener", "us_listing_master"])
def test_preopen_lead_not_accepted_on_other_calendars(kind):
    row = dict(_regular(), kind=kind, reservation_lead_seconds=300)
    with pytest.raises(ValueError, match="protected_calendar_invalid"):
        _boundary(row, "2026-12-04T08:10:01+09:00")


def test_previous_day_reservation_survives_midnight_and_stock_dates_do_not_recur():
    row = dict(timezone="Asia/Seoul", weekdays=[4], hour=23, minute=0,
               kind="stock_screener", dates=["2026-12-04"], reservation_seconds=7200)
    now = _time("2026-12-05T00:30:00+09:00")
    assert _boundary(row, now) == now
    later = _time("2026-12-11T23:30:00+09:00")
    assert _boundary(row, later) == later + timedelta(hours=6)
    # Explicit one-off windows continue to protect only their supplied interval.
    policy = {"protected_windows": [{"starts_at": "2026-12-04T17:00:00+09:00",
                                      "ends_at": "2026-12-04T17:30:00+09:00"}]}
    due = _time("2026-12-04T17:00:01+09:00")
    assert protected_boundary(policy, starts=due, ends=due + timedelta(hours=3)) == due


@pytest.mark.parametrize("change", [dict(hour=24), dict(minute=-1), dict(reservation_seconds=0),
                                         dict(reservation_seconds=True), dict(dates=["not-a-date"])])
def test_invalid_priority_configuration_cannot_silently_drop_protection(change):
    row = dict(_regular(), **change)
    with pytest.raises(ValueError, match="protected_calendar_invalid"):
        _boundary(row, "2026-12-04T08:10:01+09:00")


def test_latest_queue_waits_past_due_and_freezes_after_terminal(request_fixture, queue_clock, monkeypatch, tmp_path):
    jobs, _, _, lease = request_fixture
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    routine = tmp_path / "regular"
    jobs.policy["protected_calendar"] = [_regular(run_root=str(routine))]
    monkeypatch.setattr("app.services.research_jobs.datetime", worker.datetime)
    queue_clock.value = _time("2026-12-04T08:10:01+09:00")
    subject = dict(ticker="TEST", market="US", exchange="NASDAQ", request_id="after-due",
                   intent="EXECUTE_RESEARCH")
    jobs.request(subject, authenticated_ingress=True)
    original = jobs.request_record("after-due")
    called = []

    def run(request, **_kwargs):
        called.append(request)
        return {"status": "PARTIAL", "missing": ["SYNTHETIC_SOURCE"]}

    for extra in (0, 4, 1200):
        queue_clock.value = _time("2026-12-04T08:10:01+09:00") + timedelta(seconds=extra)
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
        assert jobs.request_record("after-due") == original
    session = routine / "us-2026-12-03"
    session.mkdir(parents=True)
    durable_json(session / "intent.json", dict(market="us", session="2026-12-03", normal_messages_sent=False))
    durable_json(session / "terminal.json", dict(status="STOPPED_NO_SEND", normal_messages_sent=False))
    # A terminal is not authority to override a still-owned shared lease.
    with lease.acquire():
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
        assert jobs.request_record("after-due") == original and not called
    worker.drain_queue_once(jobs, shared_lease=lease, executor=run)
    assert len(called) == 1
    assert _time(called[0]["analysis_as_of"]) == queue_clock.value + timedelta(seconds=STANDING_IDENTITY_SECONDS)
    assert jobs.request_record("after-due")["execution"] == called[0]


def test_preopen_calendar_end_does_not_release_active_shared_lease(request_fixture, queue_clock, monkeypatch):
    jobs, _, _, lease = request_fixture
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    jobs.policy["protected_calendar"] = [dict(
        timezone="Asia/Seoul", weekdays=[0, 1, 2, 3, 4], hour=7, minute=30,
        kind="preopen", market="kr", reservation_seconds=300, reservation_lead_seconds=300)]
    monkeypatch.setattr("app.services.research_jobs.datetime", worker.datetime)
    queue_clock.value = _time("2026-12-11T07:34:59+09:00")
    subject = dict(ticker="TEST", market="US", exchange="NASDAQ", request_id="active-preopen",
                   intent="EXECUTE_RESEARCH")
    assert jobs.request(subject, authenticated_ingress=True)["status"] == "QUEUED"
    original = jobs.request_record("active-preopen")
    calls = []

    def run(request, **_kwargs):
        calls.append(request)
        return {"status": "PARTIAL", "missing": ["SYNTHETIC_SOURCE"]}

    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
    queue_clock.value += timedelta(seconds=1)
    with lease.acquire():
        assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
        assert jobs.request_record("active-preopen") == original and not calls
    worker.drain_queue_once(jobs, shared_lease=lease, executor=run)
    assert len(calls) == 1


def test_dispatch_boundary_recheck_defers_without_freezing_latest(request_fixture, queue_clock, monkeypatch):
    jobs, _, _, lease = request_fixture
    jobs.policy["common_research"]["markets"]["us"] = {
        "providers": ["kiwoom", "sec_edgar"], "identity_discovery": True}
    jobs.policy["protected_calendar"] = [_regular()]
    monkeypatch.setattr("app.services.research_jobs.datetime", worker.datetime)
    queue_clock.value = _time("2026-12-04T06:00:00+09:00")
    subject = dict(ticker="TEST", market="US", exchange="NASDAQ", request_id="preflight-delay",
                   intent="EXECUTE_RESEARCH")
    jobs.request(subject, authenticated_ingress=True)
    original = jobs.request_record("preflight-delay")
    original_dispatch = approval.dispatch_approved_plan
    delayed = [True]

    def delayed_dispatch(*args, **kwargs):
        callback = kwargs["on_dispatch"]

        def cross_due(scope):
            assert approval.research_shared_lease_fds()
            if delayed:
                delayed.pop()
                queue_clock.value = _time("2026-12-04T08:10:01+09:00")
            callback(scope)

        return original_dispatch(*args, **dict(kwargs, on_dispatch=cross_due))

    monkeypatch.setattr(worker, "dispatch_approved_plan", delayed_dispatch)
    called = []

    def run(request, **_kwargs):
        called.append(request)
        return {"status": "PARTIAL", "missing": ["SYNTHETIC_SOURCE"]}

    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
    assert not called and jobs.request_record("preflight-delay") == original
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()
    assert jobs.read_state(original)["status"] == "QUEUED"
    queue_clock.value = _time("2026-12-04T12:40:01+09:00")
    worker.drain_queue_once(jobs, shared_lease=lease, executor=run)
    assert len(called) == 1
    assert _time(called[0]["analysis_as_of"]) == queue_clock.value + timedelta(seconds=90)


@pytest.mark.parametrize('delayed_stage', ['plan', 'dispatch_entry'])
def test_latest_local_preflight_time_expiry_keeps_unfrozen_queue(
        request_fixture, queue_clock, monkeypatch, delayed_stage):
    jobs, _, _, lease = request_fixture
    jobs.policy['common_research']['markets']['us'] = {
        'providers': ['kiwoom', 'sec_edgar'], 'identity_discovery': True}
    jobs.policy['protected_calendar'] = [_regular()]
    monkeypatch.setattr('app.services.research_jobs.datetime', worker.datetime)
    queue_clock.value = _time('2026-12-04T06:00:00+09:00')
    subject = dict(ticker='TEST', market='US', exchange='NASDAQ', request_id='slow-local-preflight',
                   intent='EXECUTE_RESEARCH')
    jobs.request(subject, authenticated_ingress=True)
    original_record = jobs.request_record(subject['request_id'])
    original_plan, original_dispatch = jobs._plan, worker.dispatch_approved_plan
    delayed = [True]

    def plan(*args, **kwargs):
        result = original_plan(*args, **kwargs)
        if delayed_stage == 'plan' and delayed:
            delayed.pop()
            queue_clock.value += timedelta(seconds=100)
        return result

    def dispatch(*args, **kwargs):
        if delayed_stage == 'dispatch_entry' and delayed:
            delayed.pop()
            # Resume after the entire tentative execution window, before the
            # dispatch function's own window check and before RUNNING exists.
            queue_clock.value = _time('2026-12-04T12:40:01+09:00')
        return original_dispatch(*args, **kwargs)

    monkeypatch.setattr(jobs, '_plan', plan)
    monkeypatch.setattr(worker, 'dispatch_approved_plan', dispatch)
    calls = []

    def run(request, **_kwargs):
        calls.append(request)
        return {'status': 'PARTIAL', 'missing': ['SYNTHETIC_SOURCE']}

    assert worker.drain_queue_once(jobs, shared_lease=lease, executor=run) is None
    assert not calls and jobs.request_record(subject['request_id']) == original_record
    assert jobs.read_state(original_record)['status'] == 'QUEUED'
    assert not (jobs.root / worker.DISPATCH_RECEIPT).exists()
    queue_clock.value = _time('2026-12-04T12:40:02+09:00')
    worker.drain_queue_once(jobs, shared_lease=lease, executor=run)
    assert len(calls) == 1
    assert _time(calls[0]['analysis_as_of']) == queue_clock.value + timedelta(seconds=90)
