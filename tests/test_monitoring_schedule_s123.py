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

def test_policy_calendar_moves_only_two_rows_and_reservations_follow_dst():
    from app.services.research_schedule_priority import with_monitoring_schedule_reservations, protected_boundary
    legacy_us=dict(kind='regular',market='us',timezone='Asia/Seoul',weekdays=[1,2,3,4,5],
        hour=8,minute=10,reservation_seconds=16200,run_root='/regular/us')
    legacy_kr=dict(kind='preopen',market='kr',timezone='Asia/Seoul',weekdays=list(range(5)),
        hour=7,minute=30,reservation_seconds=1200,reservation_lead_seconds=300)
    unrelated=dict(kind='stock',timezone='Asia/Seoul',weekdays=list(range(5)),hour=17,minute=0)
    policy=dict(protected_calendar=[legacy_us,legacy_kr,unrelated],other='unchanged')
    updated=with_monitoring_schedule_reservations(policy)
    us,kr,stock=updated['protected_calendar']
    assert stock==unrelated and updated['other']=='unchanged'
    assert policy['protected_calendar'][0]['hour']==8
    assert us==dict(legacy_us,timezone='America/New_York',weekdays=list(range(5)),hour=16,minute=0)
    assert kr==dict(legacy_kr,hour=8,minute=0)
    assert with_monitoring_schedule_reservations(updated)==updated
    for due in ('2026-12-18T06:00:00+09:00','2027-07-07T05:00:00+09:00','2026-12-18T07:55:00+09:00'):
        now=datetime.fromisoformat(due); before=now-timedelta(seconds=1)
        row=kr if now.hour==7 else us
        assert protected_boundary({'protected_calendar':[row]},starts=before,ends=now+timedelta(hours=1))==now
    with pytest.raises(ValueError,match='reservation_conflict'):
        with_monitoring_schedule_reservations(dict(protected_calendar=[dict(legacy_us,hour=9),legacy_kr]))

def test_read_only_latest_selection_uses_new_and_old_clocks():
    from app.services.monitoring_regular_status import _expected
    from app.services.monitoring_report import _opening_expected
    time_at=lambda s:datetime.fromisoformat(s+'+09:00')
    assert _expected('us',time_at('2026-12-18T05:59:59'))[0]==date(2026,12,16)
    assert _expected('us',time_at('2026-12-18T06:00:00'))[0]==date(2026,12,17)
    assert _opening_expected('kr',time_at('2026-12-18T07:59:59'))==date(2026,12,17)
    assert _opening_expected('kr',time_at('2026-12-18T08:00:00'))==date(2026,12,18)

def test_installed_plist_calendar_changes_only_times():
    from app.services.monitoring_schedule import migrate_existing_launch_calendar, us_regular_launch_calendar
    us=dict(Label='org.test.us',ProgramArguments=['python','job'],StartCalendarInterval=[
        dict(Hour=8,Minute=10,Weekday=w) for w in range(2,7)],RunAtLoad=False,KeepAlive=False)
    updated=migrate_existing_launch_calendar(us,role='us_regular')
    assert updated==dict(us,StartCalendarInterval=us_regular_launch_calendar())
    assert migrate_existing_launch_calendar(updated,role='us_regular')==updated
    assert us['StartCalendarInterval'][0]['Hour']==8
    kr=dict(us,Label='org.test.kr',StartCalendarInterval=[
        dict(Hour=7,Minute=30,Weekday=w) for w in range(1,6)])
    updated=migrate_existing_launch_calendar(kr,role='kr_preopen')
    assert updated==dict(kr,StartCalendarInterval=[dict(Hour=8,Minute=0,Weekday=w) for w in range(1,6)])
    assert migrate_existing_launch_calendar(updated,role='kr_preopen')==updated
    dayless=dict(kr,StartCalendarInterval=dict(Hour=7,Minute=30))
    assert migrate_existing_launch_calendar(dayless,role='kr_preopen')['StartCalendarInterval']==dict(Hour=8,Minute=0)
    with pytest.raises(ValueError,match='not_recurring'):
        migrate_existing_launch_calendar(dict(kr,StartCalendarInterval=dict(Hour=7,Minute=30,Day=18)),role='kr_preopen')
