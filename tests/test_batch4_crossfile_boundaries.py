"""Cross-file selection and observation boundaries; providers are mocked only."""
import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from app.jobs import preopen_briefing as job
from app.services.preopen_briefing import preopen_window
from app.services.preopen_summary import render_opening_summary


def test_complete_backfill_over_partial_regular_never_prepares_b2_compensation(tmp_path, monkeypatch):
    at = datetime.fromisoformat('2026-12-07T08:30:00-05:00')
    clock = lambda: at
    run_roots = {'kr': tmp_path / 'kr', 'us': tmp_path / 'us'}
    base = SimpleNamespace(expected_session=date(2026, 12, 4), status='PARTIAL',
        expected_cycle_status='PARTIAL', selected_status='COMPLETE', selected_kind='REGULAR_BACKFILL',
        session=date(2026, 12, 4), cutoff=None, completed_at=None, messages=(), rows=(),
        generation_id='verified-backfill-consumer', messages_sha256=None, source_generation_id=None,
        subjects=(), code_commit=None, terminal={}, omitted={}, is_current=True, query_rows=lambda: ())
    configuration = SimpleNamespace(enabled=True, preopen_b2_completion_enabled=True,
        one_shot=None, market='us', run_root=run_roots['us'])
    calls = []

    def forbidden_compensation(*args, **kwargs):
        raise AssertionError('COMPLETE backfill cannot enter partial-result compensation')

    async def collect(market, *, enable_network, **scope):
        calls.append(enable_network)
        return dict(market=[], events={}, coverage=[], requests={})

    monkeypatch.setattr(job, 'utc_now', clock)
    monkeypatch.setattr(job, 'read_preopen_base', lambda *args, **kwargs: base)
    monkeypatch.setattr(job, '_verify_local_code_pin', forbidden_compensation)
    monkeypatch.setattr(job, 'prepare_supplement', forbidden_compensation)
    monkeypatch.setattr(job, 'collect_preopen_sources', collect)
    monkeypatch.setattr(job, 'effective_view', lambda *_: SimpleNamespace(metadata={}))
    monkeypatch.setattr(job, 'render_briefing', lambda *args, **kwargs: [
        dict(message_id='MARKET_US', text='보존된 완료 보충 기준본'),
        dict(message_id='SUMMARY_US', text='신규 모델 보충 실행 없음')])
    lease = tmp_path / 'shared.lock'
    lease.touch()
    result = asyncio.run(job.run_preopen('us', run_roots=run_roots, preview_root=tmp_path / 'preview',
        clock=clock, collect=True, shared_lease_path=lease, configuration=configuration))
    assert result['status'] == 'COMPLETE' and result['mode'] == 'NO_SEND'
    metadata = json.loads(Path(result['preview_path']).read_text())['metadata']
    assert calls == [True]
    assert metadata['expected_cycle_status'] == 'PARTIAL'
    assert metadata['selected_base_kind'] == 'REGULAR_BACKFILL'
    assert metadata['selected_base_status'] == 'COMPLETE'
    assert metadata['model_calls'] == 0 and metadata['supplement_status'] is None
    assert not list((tmp_path / 'preview').rglob('recovery-eligibility.json'))


def test_summary_cannot_use_observation_received_after_actual_freeze_time():
    at = datetime.fromisoformat('2026-12-07T08:31:00-05:00')
    base = SimpleNamespace(cutoff=None, is_current=True, session=date(2026, 12, 4), messages=[])
    common = dict(series='DGS10', provider='fred', unit='percent', observed_date='2026-12-04',
                  previous_observed_date='2026-12-03', observation_origin='OPENING_HTTP')
    sources = dict(coverage=[], market=[
        dict(common, value=4.25, source_ref='retained-before-freeze', recorded_at='2026-12-07T08:30:00-05:00'),
        dict(common, value=9.99, source_ref='received-after-freeze', recorded_at='2026-12-07T08:32:00-05:00')])
    summary = render_opening_summary('us', preopen_window('us', at), base, sources, at,
        stocks=[], labels={}, changes=[], base_status='완료')
    assert '4.25%' in summary
    assert '9.99%' not in summary
