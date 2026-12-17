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

def test_kr_preopen_window_after_nxt_start():
    from app.services.preopen_briefing import preopen_window
    local=date(2026,12,18)
    at=lambda h,m:datetime.combine(local,time(h,m),KST)
    assert preopen_window('kr',at(7,30)) is None
    window=preopen_window('kr',at(8,0))
    assert window and window.collection_start==at(8,0)
    assert window.collection_end==at(8,15)
    assert window.delivery_end==at(8,20)
    assert preopen_window('kr',at(8,20)) is None
    assert preopen_window('kr',at(8,10)+timedelta(days=1)) is None

def test_wrong_us_slot_stops_before_pin_or_source(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.jobs import unified_market_snapshot as job
    monkeypatch.setattr(job,'read_local_configuration',lambda *a:SimpleNamespace(enabled=True,mode='NO_SEND'))
    monkeypatch.setattr(job,'_local_model_cap',lambda *a:0)
    def forbidden(*args,**kwargs):
        raise AssertionError('wrong clock touched production pin')
    monkeypatch.setattr(job,'_verify_local_code_pin',forbidden)
    result=asyncio.run(job.run_local_scheduled('ignored','us',now=datetime(2026,12,18,5,tzinfo=KST)))
    assert result==dict(status='NO_RUN',reason='US_REGULAR_OTHER_CLOCK_SLOT',normal_messages_sent=False)

def test_opening_quote_not_requested_is_not_a_failed_request_or_price_observation():
    from app.services.preopen_collection_report import (
        collection_report, opening_quote_scope, opening_quote_scope_note,
    )
    rows=[dict(topic='quotes',provider='premarket',status='NOT_QUERIED',reason='ELIGIBLE_SOURCE_UNVERIFIED',
               http_capture=dict(status='NO_REQUEST',attempts=[])),
          dict(topic='news',provider='naver',status='NO_SIGNIFICANT_CHANGE',queried_at='2026-12-18',
               http_capture=dict(attempts=[{'http_status':200}]))]
    report=collection_report('kr',dict(requests={'naver':1},coverage=rows),network_requested=True,
                               network_client_ready=True,capture_configured=True,roster_count=7,identity_count=7)
    assert report['captured_http_attempts']==1
    assert report['opening_quote_collection_status']=='NOT_REQUESTED_UNVERIFIED_SOURCE'
    assert '자동 요청 미실행' in opening_quote_scope_note(rows)
    retained=dict(topic='quotes',provider='kis',status='OBSERVED',ticker='005930',ws_receipt={'receipt_sha256':'a'*64})
    assert opening_quote_scope(rows+[retained])=='NOT_REQUESTED_UNVERIFIED_SOURCE'
    queried=dict(topic='quotes',provider='kis',status='UNAVAILABLE',ticker='005930',queried_at='2026-12-18')
    assert opening_quote_scope(rows+[queried])=='REQUESTED'
    assert opening_quote_scope_note(rows+[queried]) is None
    assert opening_quote_scope_note([dict(rows[0],status='UNAVAILABLE')]) is None # legacy archives

def test_report_brief_has_explicit_quote_scope():
    from app.services.investor_report_brief import _opening_actions
    doc=dict(stocks=[],opening_capture_present=False,opening_coverage=[dict(topic='quotes',provider='premarket',
      status='NOT_QUERIED',reason='ELIGIBLE_SOURCE_UNVERIFIED')])
    assert '장전 주식 시세 자동 요청 미실행' in _opening_actions(doc)

def test_compact_production_summary_keeps_unrequested_quote_separate():
    from app.services import preopen_briefing as briefing
    from tests.test_batch4_render_compact import AT, fixture
    base, sources=fixture()
    sources['coverage'].append(dict(topic='quotes',provider='premarket',status='NOT_QUERIED',
        reason='ELIGIBLE_SOURCE_UNVERIFIED',http_capture=dict(status='NO_REQUEST',attempts=[])))
    messages=briefing.render_briefing('us',briefing.preopen_window('us',AT),base,sources,AT,
        presentation_version=briefing.PREOPEN_COMPACT_V3)
    summary=next(row['text'] for row in messages if row['message_id']=='SUMMARY_US')
    assert '장전 실제 가격 미확보' in summary
    assert '장전 주식 시세 자동 요청 미실행' in summary
    assert not any(row.get('report_opening',{}).get('confirmed') for row in messages)
