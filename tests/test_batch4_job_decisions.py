"""Opening skip reasons and immutable replay without a supplier or model call."""
import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.jobs import preopen_briefing as job


def _base():
    return SimpleNamespace(expected_session=date(2026, 12, 4), status='FAILED',
        session=None, cutoff=None, completed_at=None, messages=(), rows=(),
        generation_id=None, messages_sha256=None, source_generation_id=None,
        subjects=(), code_commit=None, terminal={}, omitted={}, is_current=False,
        query_rows=lambda: ())


@pytest.mark.parametrize('mode,expected_calls,reason', [
    ('offline', [False], 'NETWORK_NOT_REQUESTED'),
    ('busy', [False], 'SHARED_LEASE_BUSY'),
    ('missing', [False], 'SHARED_LEASE_UNAVAILABLE'),
    ('deadline', [False], 'COLLECTION_DEADLINE_REACHED'),
    ('timeout', [True, False], 'COLLECTOR_TIMEOUT'),
    ('network', [True], None),
])
def test_source_decision_and_closed_opening_do_not_repeat_collection(tmp_path, monkeypatch,
                                                                  mode, expected_calls, reason):
    at = datetime.fromisoformat('2026-12-07T08:56:00-05:00' if mode == 'deadline'
                                else '2026-12-07T08:30:00-05:00')
    calls, selections, presentations = [], [], []

    def select(root, market, session, **options):
        selections.append(options['as_of'])
        return _base()

    async def collect(market, *, enable_network, **scope):
        calls.append(enable_network)
        if enable_network and mode == 'timeout':
            raise TimeoutError
        return dict(market=[], events={}, coverage=[], requests={}, collection_report={
            'contract': 'PREOPEN_COLLECTION_REPORT_V1', 'network_requested': enable_network,
            'captured_http_attempts': 0, 'zero_http_reasons': ['LOOKUP_ROSTER_EMPTY']})

    def render(*args, **options):
        presentations.append(options['presentation_version'])
        return [dict(message_id='MARKET_US', text='합성 장전 · 신규 금융 요청 없음'),
                dict(message_id='SUMMARY_US', text='합성 요약 · 분석 기준 없음')]

    monkeypatch.setattr(job, 'read_preopen_base', select)
    monkeypatch.setattr(job, 'collect_preopen_sources', collect)
    monkeypatch.setattr(job, 'effective_view', lambda *_: SimpleNamespace(metadata={}))
    monkeypatch.setattr(job, 'render_briefing', render)
    lease = tmp_path / 'shared.lock'
    lease.touch()
    kwargs = dict(run_roots={'kr': tmp_path / 'kr', 'us': tmp_path / 'us'},
        preview_root=tmp_path / 'preview', clock=lambda: at, collect=mode != 'offline',
        shared_lease_path=None if mode == 'missing' else lease)
    if mode == 'busy':
        with job._local_lock(lease, existing=True):
            result = asyncio.run(job.run_preopen('us', **kwargs))
    else:
        result = asyncio.run(job.run_preopen('us', **kwargs))
    assert result['status'] == 'COMPLETE' and result['mode'] == 'NO_SEND'
    path = Path(result['preview_path'])
    frozen = path.read_bytes()
    metadata = json.loads(frozen)['metadata']
    assert metadata['source_execution']['skip_reason'] == reason
    assert metadata['source_execution']['collection_requested'] is (mode != 'offline')
    assert metadata['presentation_version'] == 'PREOPEN_COMPACT_V1'
    assert metadata['source_collection_report']['captured_http_attempts'] == (None if mode == 'timeout' else 0)
    if mode == 'timeout':
        assert metadata['source_requests_status'] == 'PRIOR_COLLECTOR_OUTCOME_UNKNOWN'
        assert metadata['source_collection_report']['zero_http_reasons'] == []
    assert metadata['model_calls'] == 0 and metadata['briefing_subjects'] == []
    assert calls == expected_calls and selections == [at]
    assert presentations == ['PREOPEN_COMPACT_V1']
    # A second invocation cannot retry sources or replace frozen text, even when
    # a newer successful regular/backfill may have appeared in the meantime.
    again = asyncio.run(job.run_preopen('us', **kwargs))
    assert again['duplicate'] is True
    assert path.read_bytes() == frozen and calls == expected_calls and selections == [at]
