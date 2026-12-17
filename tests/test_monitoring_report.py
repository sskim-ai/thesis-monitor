"""Report-only boundary tests; no DB, collection, model calls, or delivery."""
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from app.services.monitoring_report import monitoring_report, _opening_expected
from app.services.monitoring_regular_evidence import CONTRACT, evidence
from app.services.unified_snapshot_contract import digest
from app.services.research_no_send_run import TERMINAL

DAY = date(2026, 12, 16)
NOW = datetime.fromisoformat('2026-12-17T23:30:00+09:00')
CUTOFF = '2026-12-16T23:25:00+00:00'
FINISHED = '2026-12-17T00:25:00+00:00'


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def bundle(root, *, kind, day, generation, messages, completed=None):
    document = dict(version='investor-report-v1', NO_SEND=True, market='us', kind=kind,
                    generation=generation, completed=completed or str(day),
                    opening_session=str(day) if kind=='preopen' else None,
                    original_messages=[{k:r[k] for k in ('message_id','text')} for r in messages],
                    stocks=[dict(ticker='ABC',name='회사',status='COMPLETE',axes={'overall':'BUY'},
                                 decision_basis_session=completed or str(day))], counts={})
    root.mkdir(parents=True,exist_ok=True)
    bodies={'data': json.dumps(document).encode(), 'brief': '보존 보고서'.encode(), 'html': b'<html></html>'}
    files={}
    for role, body in bodies.items():
        path=root/f'{role}.file'; path.write_bytes(body)
        files[role]=dict(path=path.name,sha256=hashlib.sha256(body).hexdigest(),size_bytes=len(body))
    receipt=dict(version='investor-report-v1',NO_SEND=True,market='us',kind=kind,generation=generation,
                 source_messages_sha256=digest(messages),files=files)
    put(root/'manifest.json',receipt)
    return receipt


def regular(root, *, backfill=False, partial=False):
    folder=root/f'us-{DAY}'
    generation=f'local-us-{DAY}'
    put(folder/'intent.json',dict(market='us',session=str(DAY),basis='LOCAL_OPERATOR_SCHEDULED_NO_SEND'))
    selected_kind='REGULAR'
    attempt_status='PARTIAL' if partial else 'COMPLETE'
    if backfill:
        put(folder/'terminal.json',dict(status='STOPPED_NO_SEND'))
        tag='us-20261217-abcd0001'
        folder=root/'one-shot'/'2026-12-17'/tag
        put(folder/'intent.json',dict(market='us',session=str(DAY),one_shot_tag=tag))
        generation += '-once-'+tag
        selected_kind='REGULAR_BACKFILL'; attempt_status='FAILED'
    generation += '-consumer'
    child=folder/'results'/'unified-snapshot-runs'/generation
    messages=[dict(message_id='MARKET_US',text='시장'),dict(message_id='ABC',text='저장된 종목 문안')]
    receipt=bundle(child/'render'/'investor-report',kind='regular',day=DAY,generation=generation,messages=messages)
    terminal=dict(status='RENDER_VERIFIED_PARTIAL_NO_SEND' if partial else TERMINAL,
                  normal_messages_sent=False,failure_notifications_sent=False,
                  child_binding=dict(market='us',run_id=generation,cutoff=CUTOFF),
                  completed_at=FINISHED,messages=messages,messages_sha256=digest(messages),
                  investor_report=receipt,stage_receipts=[])
    put(folder/'terminal.json',terminal); put(child/'terminal.json',terminal)
    selected=dict(kind=selected_kind,status='PARTIAL' if partial else 'COMPLETE',generation=generation,
                  cutoff=CUTOFF,completed_at=FINISHED,messages_sha256=digest(messages),rows={'ABC':{'status':'COMPLETE'}})
    payload=dict(contract=CONTRACT,market='us',session=str(DAY),attempt=dict(status=attempt_status),
                 selected=selected,evidence=evidence(root,'us',DAY))
    put(root/f'monitoring-us-{DAY}.json',dict(payload=payload,sha256=digest(payload)))
    return child/'render'/'investor-report'


def opening(root):
    day=DAY; generation='local-us-2026-12-15-consumer'
    folder=root/'openings'/'us'/str(day)
    messages=[dict(message_id='MARKET_US',text='장전시장'),dict(message_id='ABC',text='장전 관찰')]
    receipt=bundle(folder/'investor-report',kind='preopen',day=day,generation=generation,
                   messages=messages,completed='2026-12-15')
    scope=dict(market='us',opening_session=str(day),destination_fingerprint='a'*64)
    key=digest(scope); relative=f'no-send/{key}/preview.json'
    meta=dict(generated_at='2026-12-16T13:31:00+00:00',base_generation_id=generation,base_session='2026-12-15',
              expected_base_session='2026-12-15',base_status='COMPLETE',selected_base_kind='REGULAR',
              selected_base_status='COMPLETE',investor_report=receipt,investor_report_directory=f'openings/us/{day}/investor-report')
    man=dict(scope=scope,session_sha256=key,mode='NO_SEND',messages=messages,messages_sha256=digest(messages),metadata=meta)
    put(root/relative,man)
    put(folder/'completed.json',dict(scope=scope,preview=relative,manifest_sha256=digest(man)))
    return folder/'investor-report'


def get(root, kind='REGULAR', **kwargs):
    args=dict(market='US',report_type=kind,date=str(DAY),now=NOW,regular_roots={'US':root},preopen_roots={'US':root})
    return monitoring_report(**(args|kwargs))


@pytest.mark.parametrize('kind,backfill,partial',[
    ('REGULAR',False,False),('REGULAR',True,False),('REGULAR',False,True),('PREOPEN',False,False)])
def test_report_summary_detail_and_read_only(tmp_path,kind,backfill,partial):
    if kind=='REGULAR':
        regular(tmp_path,backfill=backfill,partial=partial)
    else:
        opening(tmp_path)
    before={p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result=get(tmp_path,kind)
    assert result['status']=='READY' and result['report_verified'] and result['NO_SEND']
    assert result['subjects']==['ABC'] and result['brief']=='보존 보고서'
    detail=get(tmp_path,kind,ticker='abc')
    assert detail['status']=='READY' and detail['ticker']=='ABC'
    assert detail['text']==('장전 관찰' if kind=='PREOPEN' else '저장된 종목 문안')
    assert get(tmp_path,kind,ticker='XYZ')['status']=='NOT_INCLUDED'
    assert 'source' not in detail and 'destination_fingerprint' not in json.dumps(result)
    if backfill:
        assert result['scheduled_attempt']=='FAILED' and result['selected_kind']=='REGULAR_BACKFILL'
    if partial:
        assert result['selected_status']=='PARTIAL'
    if kind=='PREOPEN':
        assert result['base_session']=='2026-12-15' and result['session']=='2026-12-16'
    assert result['delivery_status']=='NOT_CHECKED'
    assert before=={p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


@pytest.mark.parametrize('kind',['REGULAR','PREOPEN'])
@pytest.mark.parametrize('damage',['brief','html','data','symlink','binding'])
def test_corrupt_report_not_exposed(tmp_path,kind,damage):
    root=regular(tmp_path) if kind=='REGULAR' else opening(tmp_path)
    if damage=='binding':
        path=(tmp_path/f'monitoring-us-{DAY}.json' if kind=='REGULAR'
              else tmp_path/'openings'/'us'/str(DAY)/'completed.json')
        path.write_text('{}')
    elif damage=='symlink':
        path=root/'brief.file'; path.rename(root/'other'); path.symlink_to(root/'other')
    else:
        (root/f'{damage}.file').write_text('changed')
    result=get(tmp_path,kind)
    assert result['status']=='UNVERIFIED' and not result['report_verified'] and 'brief' not in result


def test_latest_not_older_or_future(tmp_path):
    opening(tmp_path)
    assert get(tmp_path,'PREOPEN',date='LATEST')['status']=='MISSING'
    assert get(tmp_path,'PREOPEN',date='LATEST')['session']=='2026-12-17'
    assert get(tmp_path,'PREOPEN',date='2026-12-18')['status']=='NOT_DUE'
    assert get(tmp_path,'PREOPEN',date='2026-12-19')['status']=='NOT_SCHEDULED'
    assert get(tmp_path,'PREOPEN',preopen_roots={})['status']=='REPORT_ROOT_UNCONFIGURED'
    assert get(tmp_path,'PREOPEN',date='../bad')['status']=='UNVERIFIED'


def test_preopen_dst_and_weekend():
    assert _opening_expected('us',datetime.fromisoformat('2026-07-06T21:29:00+09:00'))==date(2026,7,2)
    assert _opening_expected('us',datetime.fromisoformat('2026-07-06T21:30:00+09:00'))==date(2026,7,6)
    assert _opening_expected('us',datetime.fromisoformat('2026-12-17T22:29:00+09:00'))==DAY
    assert _opening_expected('us',datetime.fromisoformat('2026-12-17T22:30:00+09:00'))==date(2026,12,17)
