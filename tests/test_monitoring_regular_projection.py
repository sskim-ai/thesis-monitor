"""Verify publication boundaries using the existing registered-cycle fixtures."""
import pytest

from app.services.monitoring_regular_projection import publish
from app.services.unified_run_artifacts import load_json, durable_json
from app.services.unified_snapshot_contract import digest
from tests.test_batch4_base_selection import DAY, OPEN, registered

TAG = 'us-20261124-b4a00001'


@pytest.mark.parametrize('failed,partial,backfill,state,kind', [
    (True, False, False, 'FAILED', None), (False, False, True, 'COMPLETE', 'REGULAR'),
    (True, False, True, 'FAILED', 'REGULAR_BACKFILL'),
    (False, True, False, 'PARTIAL', 'REGULAR'),
    (False, True, True, 'PARTIAL', 'REGULAR_BACKFILL')])
def test_regular_projection(tmp_path, monkeypatch, failed, partial, backfill, state, kind):
    folder, _ = registered(tmp_path, monkeypatch, failed=failed, partial=partial)
    before = (folder / 'terminal.json').read_bytes()
    if backfill:
        registered(tmp_path, monkeypatch, tag=TAG, partial=partial, complete_partial=partial)
    result = publish(tmp_path, 'us', DAY, as_of=OPEN)
    assert result['attempt']['status'] == state
    assert (result['selected'] or {}).get('kind') == kind
    if partial and backfill:
        assert result['attempt']['original']['status'] == 'PARTIAL'
    assert before == (folder / 'terminal.json').read_bytes()
    saved = load_json(tmp_path / f'monitoring-us-{DAY}.json')
    assert saved['payload'] == result and digest(result) == saved['sha256']
    assert 'event_watermarks' not in str(result) and 'company_name' not in str(result)


def test_missing_snapshot_rejects_backfill(tmp_path, monkeypatch):
    registered(tmp_path, monkeypatch, failed=True)
    folder, _ = registered(tmp_path, monkeypatch, tag=TAG)
    next(folder.rglob('snapshots/*.json')).unlink()
    assert publish(tmp_path, 'us', DAY, as_of=OPEN)['selected'] is None


@pytest.mark.parametrize('mode', ['terminal', 'intent', 'unregistered', 'future'])
def test_non_authoritative_sources(tmp_path, monkeypatch, mode):
    folder, _ = registered(tmp_path, monkeypatch)
    if mode == 'terminal':
        record = load_json(folder / 'terminal.json')
        record['messages'][-1]['text'] = 'drift'
        durable_json(folder / 'terminal.json', record)
    if mode == 'intent':
        (folder / 'terminal.json').unlink()
    if mode == 'unregistered':
        durable_json(folder / 'intent.json', {'basis': 'QC'})
    with pytest.raises(ValueError):
        publish(tmp_path, 'us', DAY, as_of=OPEN.replace(day=22) if mode == 'future' else OPEN)
    assert not list(tmp_path.glob('monitoring-*.json'))


def test_optional_writer_failure_cannot_replace_original_stop(tmp_path, monkeypatch):
    import asyncio
    from app.jobs import unified_market_snapshot as job
    from app.services import monitoring_regular_projection as projection
    from tests.test_scheduled_live_report import configure, regular_clock
    cfg, _ = configure(tmp_path, monkeypatch, 'kr')
    regular_clock(monkeypatch, 'kr')
    seen = []
    async def fail(*args, **kwargs):
        raise ValueError('original_cycle_failure')
    def denied(root, market, day):
        from pathlib import Path
        seen.append(load_json(Path(root) / f'{market}-{day}' / 'terminal.json')['status'])
        raise OSError('derived_view_unwritable')
    monkeypatch.setattr(job, '_local_registered_cycle', fail)
    monkeypatch.setattr(projection, 'publish', denied)
    with pytest.raises(ValueError, match='original_cycle_failure'):
        asyncio.run(job.run_local_scheduled(cfg, 'kr'))
    assert seen == ['STOPPED_NO_SEND']


def test_publication_after_delivery_even_on_view_error(tmp_path, monkeypatch):
    import asyncio
    from app.jobs import unified_market_snapshot as job
    from app.services import monitoring_regular_projection as projection
    from app.services.research_no_send_run import TERMINAL
    from tests.test_scheduled_live_report import configure, regular_clock
    cfg, _ = configure(tmp_path, monkeypatch, 'kr')
    regular_clock(monkeypatch, 'kr')
    order = []
    async def done(*args, **kwargs):
        return dict(status=TERMINAL, investor_report={})
    async def delivery(*args, **kwargs):
        order.append('delivery')
        return dict(physical_count=0)
    def denied(*args):
        order.append('view')
        raise OSError('derived_view_unwritable')
    monkeypatch.setattr(job, '_local_registered_cycle', done)
    monkeypatch.setattr(job, '_deliver_completed_local_report', delivery)
    monkeypatch.setattr(job, 'scheduled_report_notifier', lambda *args, **kwargs: object())
    monkeypatch.setattr(projection, 'publish', denied)
    result = asyncio.run(job.run_local_scheduled(cfg, 'kr'))
    assert order == ['delivery', 'view'] and result['report_delivery']['status'] == 'COMPLETE'
