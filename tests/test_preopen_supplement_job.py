"""Scheduled entry uses one verified regular config and holds the shared lease through B2."""
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.jobs import preopen_briefing as job
from app.jobs.unified_market_snapshot import LocalScheduleConfiguration, _local_lock
from app.services.unified_run_artifacts import sha256_bytes
from tests.test_local_launchd_entry import configuration
from tests.test_preopen_briefing import _terminal


def test_completion_config_is_opt_in_without_legacy_wire_drift(tmp_path):
    _, raw = configuration(tmp_path)
    legacy = LocalScheduleConfiguration.model_validate(raw)
    assert not legacy.preopen_b2_completion_enabled
    assert 'preopen_b2_completion_enabled' not in legacy.model_dump(mode='json')
    active = LocalScheduleConfiguration.model_validate(dict(raw, preopen_b2_completion_enabled=True))
    assert active.model_dump(mode='json')['preopen_b2_completion_enabled'] is True


@pytest.mark.parametrize('enabled,partial,at,pin_valid,expected', [
    (False, True, False, True, []),
    (True, False, False, True, []),
    (True, True, True, True, []),
    (True, True, False, False, ['pin']),
    (True, True, False, True, ['pin', 'prepare', 'after-lookups']),
])
def test_regular_gate_and_shared_lease(tmp_path, monkeypatch, enabled, partial, at, pin_valid, expected):
    _, raw = configuration(tmp_path)
    root = Path(raw['run_root'])
    config = LocalScheduleConfiguration.model_validate(dict(raw, preopen_b2_completion_enabled=enabled))
    _terminal(root, monkeypatch, completed='2026-11-23', partial=partial)
    clock = lambda: datetime.fromisoformat('2026-11-24T08:30:00-05:00')
    if not at:
        monkeypatch.setattr(job, 'utc_now', clock)
    events, calls = [], []
    def pin(_):
        events.append('pin')
        if not pin_valid:
            raise ValueError('local_schedule_clean_code_pin_required')
    def prepare(*_, now):
        assert now == clock()
        events.append('prepare')
        return SimpleNamespace(contexts={})
    async def sources(market, *, enable_network, rows, **_):
        calls.append(enable_network)
        assert [r['ticker'] for r in rows][-1] == 'ZZZ' if partial else len(rows)==1
        return dict(market=[], events={}, coverage=[])
    async def complete(plan, *, runtime, unavailable, **_):
        assert calls == [True] and runtime is unavailable is None
        with pytest.raises(BlockingIOError), _local_lock(config.shared_lease_path, existing=True):
            pytest.fail('supplement must execute inside the shared lease')
        events.append('after-lookups')
        return {}, {'worker_dispatched': 0}
    monkeypatch.setattr(job, '_verify_local_code_pin', pin)
    monkeypatch.setattr(job, 'prepare_supplement', prepare)
    monkeypatch.setattr(job, 'collect_preopen_sources', sources)
    monkeypatch.setattr(job, 'complete_supplement', complete)
    args = dict(run_roots={'us':root}, preview_root=tmp_path/'preview', configuration=config,
                collect=not at, clock=clock, shared_lease_path=config.shared_lease_path)
    result = asyncio.run(job.run_preopen('us', **args))
    assert events == expected
    assert result['mode']=='NO_SEND' and not result['normal_messages_sent']
    meta = json.loads(Path(result['preview_path']).read_bytes())['metadata']
    assert meta['model_calls']==0
    if not pin_valid:
        assert meta['supplement_status']=='CODE_PIN_UNAVAILABLE'
    with _local_lock(config.shared_lease_path, existing=True):
        assert asyncio.run(job.run_preopen('us', **args))['duplicate']
    assert calls == [not at]


@pytest.mark.parametrize('failure,expected,calls', [
    ('prepare', 'BASE_RENDER_INPUT_UNAVAILABLE', 0),
    ('complete', 'OUTCOME_UNKNOWN', None),
])
def test_optional_io_failure_preserves_base_without_reissuing(tmp_path, monkeypatch, failure, expected, calls):
    _, raw = configuration(tmp_path)
    root = Path(raw['run_root'])
    config = LocalScheduleConfiguration.model_validate(dict(raw, preopen_b2_completion_enabled=True))
    _terminal(root, monkeypatch, completed='2026-11-23', partial=True)
    clock = lambda: datetime.fromisoformat('2026-11-24T08:30:00-05:00')
    def prepare(_, market, window, base, root, *, now):
        assert now == clock()
        if failure == 'prepare':
            raise OSError('unavailable plan')
        return SimpleNamespace(base=base, frozen={}, contexts={})
    attempts = []
    async def complete(*args, **kwargs):
        attempts.append(1)
        raise OSError('outcome persistence unavailable')
    async def sources(market, **kwargs):
        return dict(market=[], events={}, coverage=[])
    monkeypatch.setattr(job, 'utc_now', clock)
    monkeypatch.setattr(job, '_verify_local_code_pin', lambda _: None)
    monkeypatch.setattr(job, 'prepare_supplement', prepare)
    monkeypatch.setattr(job, 'complete_supplement', complete)
    monkeypatch.setattr(job, 'collect_preopen_sources', sources)
    args = dict(run_roots={'us': root}, preview_root=tmp_path/'preview', configuration=config,
                collect=True, clock=clock, shared_lease_path=config.shared_lease_path)
    result = asyncio.run(job.run_preopen('us', **args))
    assert result['status']=='COMPLETE' and result['mode']=='NO_SEND'
    manifest = json.loads(Path(result['preview_path']).read_bytes())
    assert manifest['metadata']['model_calls'] == calls
    assert manifest['metadata']['effective_completed'] == manifest['metadata']['base_completed']
    if failure == 'prepare':
        assert manifest['metadata']['supplement_status'] == expected
    else:
        assert set(manifest['metadata']['supplement']['statuses'].values()) == {expected}
    assert asyncio.run(job.run_preopen('us', **args))['duplicate']
    assert len(attempts) == int(failure == 'complete')


@pytest.mark.parametrize('fail_source_dir', [False, True])
def test_preopen_freezes_http_receipts_without_rereading_sources(tmp_path, monkeypatch, fail_source_dir):
    lease = tmp_path / 'shared.lock'
    lease.touch()
    calls = []
    body = b'{"error":"fixture upstream 502"}'
    collector = job.collect_preopen_sources

    async def sources(market, **kwargs):
        def send(request):
            calls.append(request.url.params['symbol'])
            return httpx.Response(502, content=body)
        return await collector(market, transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(job, 'collect_preopen_sources', sources)
    args = dict(run_roots={'kr': tmp_path / 'regular'}, preview_root=tmp_path / 'preview', collect=True,
        shared_lease_path=lease, clock=lambda: datetime.fromisoformat('2026-12-01T07:30:00+09:00'),
        settings=Settings(_env_file=None, ohlcv_base_url='https://ohlcv.test', fred_api_key=None, ecos_api_key=None))
    opening = args['preview_root'] / 'openings/kr/2026-12-01'
    if fail_source_dir:
        opening.mkdir(parents=True)
        # Block only source persistence. Opening manifest and terminal remain writable.
        (opening / 'source').write_bytes(b'cannot create directory here')
    result = asyncio.run(job.run_preopen('kr', **args))
    manifest_path = Path(result['preview_path'])
    before = manifest_path.read_bytes()
    manifest = json.loads(before)
    assert manifest['mode'] == 'NO_SEND' and not result['normal_messages_sent']
    evidence = manifest['metadata']['source_receipts']
    assert len(calls) == 5 and len(evidence) == (0 if fail_source_dir else len(calls))
    failed_reads = [row for row in manifest['metadata']['source_coverage'] if row.get('reason') == 'HTTP_502']
    assert len(failed_reads) == 5
    for row in failed_reads:
        attempt, = row['http_capture']['attempts']
        assert row['status'] == 'UNAVAILABLE' and attempt['read_outcome'] == 'HTTP_502'
        assert attempt['raw_sha256'] == sha256_bytes(body) and attempt['http_status'] == 502
        if fail_source_dir:
            assert attempt['body_status'] == 'BODY_WRITE_FAILED' and attempt['receipt_status'] == 'RECEIPT_WRITE_FAILED'
            assert 'body_path' not in attempt and 'receipt_path' not in attempt
    for ref in evidence:
        receipt = json.loads((opening / ref['receipt_path']).read_bytes())
        assert (opening / receipt['body_path']).read_bytes() == body
        assert receipt['raw_sha256'] == sha256_bytes(body) and receipt['http_status'] == 502
    assert asyncio.run(job.run_preopen('kr', **args))['duplicate']
    assert len(calls) == 5 and manifest_path.read_bytes() == before
