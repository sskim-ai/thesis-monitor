"""KIS custody failures stay local to the artifact boundary and stop dispatch."""

import asyncio
from datetime import datetime
import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.jobs import preopen_briefing as opening_job
from app.jobs.unified_market_snapshot import LocalScheduleConfiguration
from app.services import kis_night_collection as night
from app.services.research_artifact_budget import ResearchArtifactBudget, artifact_scope
from tests.test_kis_night_collection import MockWire, collect, plan_at
from tests.test_local_launchd_entry import configuration
from tests.test_preopen_briefing import _terminal


@pytest.mark.parametrize(('failure', 'classification', 'code'), [
    ('outside_root', 'INTEGRITY', 'KIS_NIGHT_CACHE_ROOT_NOT_DECLARED'),
    ('free_guard', 'STORAGE', 'RESEARCH_FREE_SPACE_GUARD'),
    ('work_cap', 'STORAGE', 'RESEARCH_WORK_CAP'),
    ('symlink', 'INTEGRITY', 'KIS_NIGHT_CACHE_BUDGET_INTEGRITY'),
])
def test_real_artifact_scope_preserves_pre_dispatch_failure(tmp_path, monkeypatch, failure, classification, code):
    run, cache = tmp_path/'run', tmp_path/'sibling-cache'
    cache.mkdir()
    roots = {run:'source'} if failure == 'outside_root' else night.kis_night_artifact_roots({run:'source'}, cache)
    plan = plan_at(cache)
    if failure == 'symlink':
        (cache/'unexpected').symlink_to(run)
    if failure == 'work_cap':
        (cache/'existing-corpus').write_bytes(b'x' * 1024)
    free = 1 if failure == 'free_guard' else 20 * 1024**3
    monkeypatch.setattr('app.services.research_artifact_budget.os.statvfs',
                        lambda _: SimpleNamespace(f_bavail=free, f_frsize=1))
    budget = ResearchArtifactBudget(roots=roots, work_cap=512)
    wire = MockWire()
    with artifact_scope(budget), pytest.raises(night.KisNightCustodyError) as error:
        asyncio.run(collect(cache, wire, plan))
    receipt = error.value.receipt
    assert receipt['classification'] == classification
    assert receipt.get('capacity_code', receipt['code']) == code
    assert receipt['artifact_role'] == 'CACHE_ROOT' and not wire.calls
    assert (cache/'existing-corpus').exists() == (failure == 'work_cap')


def test_source_copy_failure_leaves_original_and_conflicting_copy_unchanged(tmp_path):
    cache, destination = tmp_path/'cache', tmp_path/'source-copy'
    wire = MockWire()
    result = asyncio.run(collect(cache, wire, plan_at(cache)))
    expected = night.copy_kis_night_admissions(result, cache, destination)
    row = result['admissions'][0]
    copy = destination/row['body_path']
    original = cache/row['body_path']
    before = original.read_bytes()
    copy.write_bytes(b'different content from original')
    with pytest.raises(night.KisNightCustodyError, match='KIS_NIGHT_IMMUTABLE_ARTIFACT_CONFLICT') as error:
        night.copy_kis_night_admissions(result, cache, destination)
    assert error.value.receipt['artifact_role'] == 'SOURCE_COPY'
    assert original.read_bytes() == before and copy.read_bytes() == b'different content from original'
    assert expected['original_count'] == 7


def test_opening_storage_stop_never_reenters_collection_or_fires_supplement(tmp_path, monkeypatch):
    _, raw = configuration(tmp_path)
    root = Path(raw['run_root'])
    config = LocalScheduleConfiguration.model_validate(dict(raw, preopen_b2_completion_enabled=True))
    _terminal(root, monkeypatch, completed='2026-11-23', partial=True)
    original = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    clock = lambda: datetime.fromisoformat('2026-11-24T08:30:00-05:00')
    monkeypatch.setattr(opening_job, 'utc_now', clock)
    monkeypatch.setattr(opening_job, '_verify_local_code_pin', lambda *_: None)
    monkeypatch.setattr(opening_job, 'prepare_supplement', lambda *_: SimpleNamespace(contexts={'TEST': object()}))
    monkeypatch.setattr(opening_job, '_supplement_runtime', lambda *_: pytest.fail('A worker must not run'))
    attempts = []

    async def source_error(_, *, enable_network, **kwargs):
        attempts.append(enable_network)
        error = OSError(errno.ENOSPC, 'protected storage detail')
        raise night.KisNightCustodyError('KIS_NIGHT_ARTIFACT_WRITE_FAILED', 'SOURCE_COPY',
                                        classification='STORAGE', cause=error)

    monkeypatch.setattr(opening_job, 'collect_preopen_sources', source_error)
    args = dict(run_roots={'us':root}, preview_root=tmp_path/'preview', configuration=config,
                collect=True, clock=clock, shared_lease_path=config.shared_lease_path)
    for _ in range(2):
        view = asyncio.run(opening_job.run_preopen('us', **args))
        assert view['status'] == 'STOPPED_NO_SEND' and view['model_calls'] == 0
    assert attempts == [True]
    marker, = (tmp_path/'preview').rglob(opening_job.KIS_CUSTODY_STOP)
    assert json.loads(marker.read_bytes()) == {
        'code':'KIS_NIGHT_ARTIFACT_WRITE_FAILED', 'classification':'STORAGE',
        'artifact_role':'SOURCE_COPY', 'errno':errno.ENOSPC,
    }
    assert {p: p.read_bytes() for p in original} == original
