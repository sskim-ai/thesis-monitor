"""Offline entrypoint integration; no financial or model invocation."""
import asyncio
import json
from datetime import datetime, timedelta
import pytest
from app.jobs import unified_market_snapshot as job
from tests.test_local_launchd_entry import configuration, code_pin
from tests.test_c28_integration import clock

TAG='us-20261205-bf123456'
AT=datetime.fromisoformat('2026-12-05T10:00:00+09:00')
SUBJECTS=('CORZ','CPNG','CRCL','GOOGL','HUT','IBM','MU','RXRX','SKHY','SNDK','TSLA','TSM','WRD','WULF')


def setup(tmp_path, monkeypatch, **overrides):
    path, value=configuration(tmp_path)
    value.update(all_stage_timeout_retry=True, core_timeout_retry_mode='SPLIT_SINGLETON_V2',
        model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2',
        one_shot=dict(tag=TAG,scheduled_at=AT.isoformat(),target_session='2026-12-04'))
    value.update(overrides)
    path.write_text(json.dumps(value))
    code_pin(monkeypatch)
    clock(monkeypatch,AT)
    monkeypatch.setattr(job,'_local_monitoring_subjects',lambda config:SUBJECTS)
    return path


def test_new_v2_once_does_not_reopen_old_run_or_use_old_caps(tmp_path,monkeypatch):
    path=setup(tmp_path,monkeypatch)
    normal=tmp_path/'runs/us-2026-12-04'
    normal.mkdir(parents=True)
    original=b'{"status":"FAILED_NO_SEND"}'
    (normal/'terminal.json').write_bytes(original)
    calls=[]
    async def cycle(config,directory,session,**kwargs):
        assert session=='2026-12-04'
        assert kwargs['one_shot_tag']==TAG
        assert kwargs['registered_subjects']==SUBJECTS
        assert job.uses_regular_source(config,TAG)
        assert job.regular_night_run_root(config,directory,TAG)==tmp_path/'runs'
        calls.append(directory)
        return dict(status='SYNTHETIC_BOUNDARY_ONLY',normal_messages_sent=False)
    monkeypatch.setattr(job,'_local_registered_cycle',cycle)
    result=asyncio.run(job.run_local_scheduled(path,'us',now=AT,one_shot_tag=TAG))
    assert result['status']=='SYNTHETIC_BOUNDARY_ONLY'
    assert len(calls)==1
    intent=json.loads((calls[0]/'intent.json').read_bytes())
    assert intent['max_http'] is None and intent['max_http_basis']=='PENDING_FROZEN_SOURCE_PLAN'
    assert intent['max_models']==108
    assert intent['model_per_call_seconds']==300 and intent['model_inter_call_seconds']==15
    assert intent['core_timeout_retry_mode']=='SPLIT_SINGLETON_V2'
    assert intent['model_maximum_attempts_per_context']==3
    assert (normal/'terminal.json').read_bytes()==original
    assert asyncio.run(job.run_local_scheduled(path,'us',now=AT,one_shot_tag=TAG))['reason']=='SESSION_ALREADY_CONSUMED'
    assert len(calls)==1


def test_wrong_target_and_closed_slot_fail_without_calls(tmp_path,monkeypatch):
    path=setup(tmp_path,monkeypatch,one_shot=dict(tag=TAG,scheduled_at=AT.isoformat(),target_session='2026-12-03'))
    monkeypatch.setattr(job,'_local_registered_cycle',lambda *a,**kw:pytest.fail('must_not_start'))
    assert asyncio.run(job.run_local_scheduled(path,'us',now=AT,one_shot_tag=TAG))['reason']=='SESSION_NOT_COMPLETED_OR_CLOSED'
    assert asyncio.run(job.run_local_scheduled(path,'us',now=AT+timedelta(minutes=10),one_shot_tag=TAG))['reason']=='ONE_SHOT_SLOT_CLOSED'
