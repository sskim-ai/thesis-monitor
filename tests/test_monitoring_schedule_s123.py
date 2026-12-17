from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
import pytest
from app.services.monitoring_schedule import (
    natural_us_regular_window, opening_times, regular_slots,
)
from app.services.unified_market_run import scheduled_slots, target_session
from app.services.unified_runtime_v2 import scheduled_slots as v2_slots

KST = ZoneInfo('Asia/Seoul')

@pytest.mark.parametrize('day,hour,minute,session', [
    ('2026-12-17',8,10,'2026-12-16'),  # exact historic schedule
    ('2026-12-18',6,0,'2026-12-17'),
    ('2026-12-25',6,0,'2026-12-24'),   # early close already past, no new earlier launch
    ('2026-12-26',6,0,None),           # holiday
    ('2027-03-13',6,0,'2027-03-12'),   # before DST
    ('2027-03-16',5,0,'2027-03-15'),   # after DST
    ('2027-07-07',5,0,'2027-07-06'),
    ('2027-11-06',5,0,'2027-11-05'),
    ('2027-11-09',6,0,'2027-11-08'),
])
def test_regular_slots_and_exchange_session(day,hour,minute,session):
    local=date.fromisoformat(day)
    first=datetime.combine(local,time(hour,minute),KST)
    slots=scheduled_slots('us',local)
    assert slots==v2_slots('us',local)==tuple(first+timedelta(minutes=5*i) for i in range(3))
    value=target_session('us', first)
    assert (str(value) if value else None)==session

@pytest.mark.parametrize('day,allowed,wrong', [('2026-12-18',6,5),('2027-07-07',5,6)])
def test_natural_gate_rejects_other_dst_slot(day,allowed,wrong):
    d=date.fromisoformat(day); at=datetime.combine(d,time(allowed),KST)
    assert all(natural_us_regular_window(at+timedelta(minutes=m)) for m in (0,5,10,14))
    assert not natural_us_regular_window(at-timedelta(seconds=1))
    assert natural_us_regular_window(at+timedelta(minutes=59))
    assert not natural_us_regular_window(at+timedelta(hours=1))
    assert not natural_us_regular_window(datetime.combine(d,time(wrong),KST))

def test_other_markets_and_history_remain():
    d=date(2026,12,18)
    assert scheduled_slots('kr',d)[0].time()==time(16)
    assert v2_slots('kr',d)[0].time()==time(16,10)
    assert opening_times('kr',date(2026,12,17))==(time(7,30),time(7,45),time(7,50))
    assert opening_times('kr',d)==(time(8),time(8,15),time(8,20))
    assert opening_times('us',d)==(time(8,30),time(8,55),time(9))
