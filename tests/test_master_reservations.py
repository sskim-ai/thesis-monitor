from datetime import datetime, timedelta
import pytest

from app.services.research_schedule_priority import (
    protected_boundary, with_us_listing_master_reservation as migrate,
)


LEGACY = dict(kind="us_listing_master", timezone="Asia/Seoul", weekdays=list(range(5)),
              hour=20, minute=0, reservation_seconds=665)
PREOPEN = dict(kind="preopen", market="us", timezone="America/New_York", weekdays=list(range(5)),
               hour=8, minute=30, reservation_seconds=300, reservation_lead_seconds=300)


def test_only_exact_master_pair_migrates():
    original = dict(protected_calendar=[PREOPEN, LEGACY])
    policy = migrate(original)
    assert original["protected_calendar"] == [PREOPEN, LEGACY]
    assert migrate(policy) == policy == migrate(dict(protected_calendar=[PREOPEN]))
    other, public, provider = policy["protected_calendar"]
    assert other == PREOPEN
    assert public == dict(LEGACY, hour=4, weekdays=list(range(7)))
    assert provider == dict(LEGACY, kind="us_provider_master", hour=0, minute=10)
    for invalid in [[public], [provider], [LEGACY, LEGACY], [public, provider, provider],
                    [public, dict(provider, minute=11)], [dict(LEGACY, reservation_seconds=660)]]:
        with pytest.raises(ValueError):
            migrate(dict(protected_calendar=invalid))


@pytest.mark.parametrize("at,expected", [
    ("15T19:30", "15T22:25"), ("14T00:09", "14T00:10"), ("15T00:10", "15T00:10"),
    ("18T00:21", "18T00:21"), ("18T00:22", "18T04:00"), ("19T00:00", "19T04:00"),
    ("20T03:59", "20T04:00"), ("21T00:00", "21T00:10")])
def test_daily_public_weekday_provider_and_preopen(at, expected):
    def local(value):
        return datetime.fromisoformat("2026-12-" + value + ":00+09:00")
    start = local(at)
    policy = migrate(dict(protected_calendar=[PREOPEN, LEGACY]))
    assert protected_boundary(policy, starts=start, ends=start+timedelta(hours=5)) == local(expected)
