"""Opening custody is admitted again by regular Source without financial egress."""

import asyncio
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.services import regular_kis_night as regular
from app.services.kis_night_collection import KIS_MASTER_URL, kis_night_artifact_roots, prepare_kis_night
from app.services.preopen_sources import collect_preopen_sources
from app.services.research_artifact_budget import ResearchArtifactBudget, artifact_scope
from app.services.unified_snapshot_contract import digest
from tests.test_kis_night_collection import PRODUCT_CODES, TOKEN, master, sample


@pytest.mark.parametrize(('market', 'hour'), [('us', '08:10'), ('kr', '16:00')])
def test_opening_original_receipts_are_reused_at_regular_start(tmp_path, monkeypatch, market, hour):
    opening_at = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
    regular_at = datetime.fromisoformat(f'2026-12-02T{hour}:00+09:00')
    as_of = opening_at
    opening_calls = []
    cache = tmp_path / 'shared-kis-cache'
    monkeypatch.setattr('app.services.research_artifact_budget.os.statvfs',
                        lambda _: SimpleNamespace(f_bavail=20 * 1024**3, f_frsize=1))
    settings = Settings(_env_file=None, kis_kr_night_rest_enabled=True, kis_kr_night_cache_dir=str(cache),
                        kis_app_key='synthetic-application-key',
                        kis_app_secret='synthetic-secret-binding', ohlcv_base_url='')
    kr_root = tmp_path / 'kr-regular'
    opening_source = tmp_path / 'kr-opening' / 'source'
    regular_source = tmp_path / f'{market}-regular' / 'source'

    def opening_wire(request):
        nonlocal as_of
        as_of += timedelta(seconds=2)
        opening_calls.append(request.url)
        if str(request.url) == KIS_MASTER_URL:
            return httpx.Response(200, content=master())
        if request.method == 'POST':
            assert request.url.path == '/oauth2/tokenP'
            return httpx.Response(200, content=TOKEN)
        assert request.url.params['FID_COND_MRKT_DIV_CODE'] == 'CM'
        product = next(name for name, code in PRODUCT_CODES.items()
                       if code == request.url.params['FID_INPUT_ISCD'])
        return httpx.Response(200, content=sample(product))

    first = asyncio.run(collect_preopen_sources(
        'kr', opening_session=opening_at.date(), rows=(), cutoff=opening_at + timedelta(minutes=15),
        run_roots={'kr': kr_root}, settings=settings, enable_network=True, clock=lambda: as_of,
        transport=httpx.MockTransport(opening_wire), capture_directory=opening_source,
    ))
    assert len(opening_calls) == 8
    opening_originals = opening_source / 'kis-night-rest'
    initial = json.loads((opening_originals / 'admission.json').read_bytes())
    assert first['night_futures']['custody']['sha256'] == digest(initial)
    assert len(initial['admissions']) == 7
    assert {row['mode'] for row in initial['admissions']} == {'NEW_ORIGINAL'}

    # The display and outbound guards use the ordinary production APIs. Only
    # the explicit mock evidence class differs from a real receipt cache.
    def synthetic_plan(**kwargs):
        return prepare_kis_night(evidence='SYNTHETIC', **kwargs)

    monkeypatch.setattr(regular, 'prepare_kis_night', synthetic_plan)
    policy_plan = regular.make_regular_night_plan(regular_at, settings=settings, kr_run_root=kr_root)
    assert regular.regular_night_slots(policy_plan, at=regular_at) == {}
    artifacts = ResearchArtifactBudget(roots=kis_night_artifact_roots({regular_source: 'source'}, cache))
    with artifact_scope(artifacts):
        final = asyncio.run(regular.collect_regular_night(
            plan=SimpleNamespace(kis_night_rest=policy_plan, frozen_at=regular_at), settings=settings, ledger=None,
            root=regular_source, inner=httpx.MockTransport(lambda _: pytest.fail('Regular sent a network request')),
            guard=lambda: None, cutoff=regular_at + timedelta(seconds=25), clock=lambda: regular_at,
        ))
    assert {row['product']: row['value'] for row in final['observations']} == {
        'KOSPI200': 840.05, 'KOSDAQ150': 1243.00,
    }
    assert not final['attempts']
    assert sorted(row['receipt_path'] for row in final['admissions']) == sorted(
        row['receipt_path'] for row in initial['admissions']
    )
    reused_originals = regular_source / 'kis-night-rest'
    for row in final['admissions']:
        assert row['mode'] == 'REUSED_ORIGINAL'
        assert datetime.fromisoformat(row['received_at']) < regular_at
        for key in ('receipt_path', 'body_path'):
            assert (reused_originals / row[key]).read_bytes() == (opening_originals / row[key]).read_bytes()
