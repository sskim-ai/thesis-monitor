"""Synthetic HTTP and custody tests. No provider contact occurs."""

import asyncio
from datetime import datetime, timedelta
import errno
from dataclasses import replace
from functools import wraps
from io import BytesIO
import json
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
from pydantic import SecretStr
import pytest

from app.services.kis_night_collection import (
    KIS_MASTER_URL, KIS_QUOTE_PATH, KIS_TR_ID, LEGACY_PLAN_CONTRACT, NOT_DISPATCHED_PROVIDER_STOP,
    KisNightTokenStore, NightDispatchTransport, NightPlan, NightResponse,
    collect_kis_night, copy_kis_night_admissions, execute_kis_night_request, prepare_kis_night,
    replay_kis_night_admissions,
)
from app.services.kis_night_rest import verified_kis_night_comparison, verified_kis_period_only


PROBE_CLOCK = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
PRODUCT_CODES = {'KOSPI200': 'A01612', 'KOSDAQ150': 'A06612'}
PRODUCT_ISINS = {'KOSPI200': 'KR4A016C0004', 'KOSDAQ150': 'KR4A066C0003'}
FULL_SLOTS = ('master', 'auth', 'KOSPI200:D', 'KOSDAQ150:D', 'KOSPI200:W',
              'KOSDAQ150:W', 'KOSPI200:M', 'KOSDAQ150:M')
CONFIG = SimpleNamespace(kis_app_key=SecretStr('synthetic-application-key'),
                         kis_app_secret=SecretStr('synthetic-secret-binding'))
TOKEN = b'{"access_token":"synthetic-memory-only-bearer","expires_in":4000}'


def master(products=PRODUCT_CODES):
    rows = {
        'KOSPI200': '1|A01612|KR4A016C0004|KOSPI 202612|x|x|1|2001|x',
        'KOSDAQ150': '3|A06612|KR4A066C0003|KOSDAQ 202612|x|x|1|3003|x',
    }
    result = BytesIO()
    with ZipFile(result, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('fo_idx_code_mts.mst', '\n'.join(rows[product] for product in products))
    return result.getvalue()


def sample(product, day='20261201', *, close=None, header=None, daily=False):
    value = close or ('840.05' if product == 'KOSPI200' else '1243.00')
    row = dict(stck_bsop_date=day, futs_oprc=value, futs_hgpr=value, futs_lwpr=value, futs_prpr=value, acml_vol='25')
    rows = [row]
    if daily:
        prior = '813.90' if product == 'KOSPI200' else '1266.00'
        rows.append(dict(stck_bsop_date='20261130', futs_oprc=prior, futs_hgpr=prior,
                         futs_lwpr=prior, futs_prpr=prior, acml_vol='30'))
    return json.dumps(dict(rt_cd='0', output1=dict(futs_shrn_iscd=header or PRODUCT_CODES[product]),
                           output2=rows)).encode()


class MockWire:
    def __init__(self, *, at=PROBE_CLOCK, responses=None):
        self.now = at
        self.responses = responses or {}
        self.calls = []

    def clock(self):
        return self.now

    async def __call__(self, request):
        self.calls.append(request.public())
        slot = request.slot
        self.now += timedelta(seconds=2)
        sent = self.now
        if slot == 'master':
            assert request.url == KIS_MASTER_URL and request.method == 'GET'
            body = master()
        elif slot == 'auth':
            assert request.method == 'POST' and request.json_body['appkey'] == 'synthetic-application-key'
            body = TOKEN
        else:
            assert request.headers['tr_id'] == KIS_TR_ID
            assert request.headers['authorization'] == 'Bearer synthetic-memory-only-bearer'
            assert request.url.endswith(KIS_QUOTE_PATH)
            body = sample(slot.partition(':')[0], daily=slot.endswith(':D'))
        status, body, elapsed = self.responses.get(slot, (200, body, 0.01))
        self.now += timedelta(seconds=elapsed)
        return NightResponse(status, body, sent, self.now, error='TIMEOUT' if status is None else None)


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def plan_at(directory, *, at=PROBE_CLOCK, **kwargs):
    return prepare_kis_night(as_of=at, cache_directory=directory, settings=CONFIG,
                             evidence='SYNTHETIC', **kwargs)


async def collect(directory, wire, plan, *, seconds=600, **kwargs):
    return await collect_kis_night(plan, execute=wire, cache_directory=directory, settings=CONFIG,
                                  clock=wire.clock, cutoff=plan.as_of + timedelta(seconds=seconds), **kwargs)


@async_test
async def test_frozen_physical_scope_reuse_and_exact_copied_receipt(tmp_path):
    cache, exported = tmp_path / 'cache', tmp_path / 'exported'
    wire = MockWire()
    plan = plan_at(cache)
    assert plan.slots == FULL_SLOTS
    assert NightPlan.from_wire(plan.to_wire()) == plan
    result = await collect(cache, wire, plan)
    assert result['physical_http'] == len(result['attempts']) == result['maximum_physical_http'] == 8
    assert len(result['admissions']) == 7
    assert [row['slot'] for row in wire.calls] == list(FULL_SLOTS)
    assert sum(row['tr_id'] == KIS_TR_ID for row in wire.calls) == 6
    requests = {row['slot']: row['params'] for row in wire.calls}
    assert requests['KOSPI200:D'] == dict(FID_COND_MRKT_DIV_CODE='CM', FID_INPUT_ISCD='A01612',
        FID_INPUT_DATE_1='20261111', FID_INPUT_DATE_2='20261202', FID_PERIOD_DIV_CODE='D')
    assert requests['KOSDAQ150:W']['FID_INPUT_DATE_1'] == '20260824'
    assert requests['KOSPI200:M']['FID_INPUT_DATE_1'] == '20250829'
    assert all(request['FID_COND_MRKT_DIV_CODE'] == 'CM' for slot, request in requests.items() if ':' in slot)
    products = {row['slot']: row['instrument'] for row in wire.calls if row['tr_id'] == KIS_TR_ID}
    assert products['KOSDAQ150:D']['isin'] == products['KOSDAQ150:W']['isin'] == 'KR4A066C0003'
    assert products['KOSDAQ150:D']['master_sha256'] == products['KOSDAQ150:W']['master_sha256']
    assert result['observations']['KOSPI200']['value'] == 840.05
    assert result['observations']['KOSDAQ150']['value'] == 1243
    for product, row in result['observations'].items():
        assert verified_kis_night_comparison(row) and row['evidence_class'] == 'SYNTHETIC'
        assert round(row['change_pct'], 2) == (3.21 if product == 'KOSPI200' else -1.82)
        assert row['reference_date'] == '2026-12-01' and row['reference_session'] == 'NIGHT'
        assert row['reference_source_record_id'] == row['night_source_record_id']
        assert row['night_periods']['W']['status'] == row['night_periods']['M']['status'] == 'IN_PROGRESS'
    pin = copy_kis_night_admissions(result, cache, exported)
    assert copy_kis_night_admissions(result, cache, exported) == pin
    replayed, replayed_pin = replay_kis_night_admissions(exported, admission_sha256=pin['sha256'])
    assert replayed['observations'] == result['observations']
    assert replayed_pin == pin
    for path in cache.rglob('*'):
        if path.is_file():
            assert b'synthetic-memory-only-bearer' not in path.read_bytes()
            assert b'synthetic-application-key' not in path.read_bytes()

    following = MockWire(at=PROBE_CLOCK + timedelta(minutes=40))
    later = plan_at(cache, at=following.clock())
    assert later.slots == () and len(later.cache_keys) == 7
    reuse = await collect(cache, following, later)
    assert not following.calls and reuse['physical_http'] == 0
    assert reuse['observations']['KOSPI200']['retrieved_at'] == result['observations']['KOSPI200']['retrieved_at']
    assert reuse['observations']['KOSPI200']['input_cutoff'] != result['observations']['KOSPI200']['input_cutoff']
    assert reuse['admitted_at'] != result['admitted_at']


@async_test
@pytest.mark.parametrize('missing', ['KOSPI200', 'KOSDAQ150'])
async def test_failed_product_and_missing_week_do_not_erase_daily(tmp_path, missing):
    healthy = next(product for product in PRODUCT_CODES if product != missing)
    failure = b'{"rt_cd":"1","msg_cd":"NO_PRICE","msg1":"missing"}'
    wire = MockWire(responses={f'{missing}:D': (200, failure, 0), f'{healthy}:W': (502, b'{}', 0)})
    result = await collect(tmp_path, wire, plan_at(tmp_path))
    assert set(result['observations']) == {healthy}
    assert set(result['observations'][healthy]['night_periods']) == {'D', 'M'}
    assert result['coverage'][f'{missing}:D'] == 'KIS_NIGHT_PROVIDER_ERROR'
    assert result['coverage'][f'{missing}:W'] == 'CAPTURED'
    assert result['coverage'][f'{healthy}:W'] == 'HTTP_FAILURE'
    assert len(wire.calls) == 8
    assert set(result['period_only']) == {missing}
    assert set(result['period_only'][missing]) == {'W', 'M'}
    assert all(verified_kis_period_only(frame) for frame in result['period_only'][missing].values())
    exported = tmp_path / 'result'
    pin = copy_kis_night_admissions(result, tmp_path, exported)
    replayed, _ = replay_kis_night_admissions(exported, admission_sha256=pin['sha256'])
    assert replayed['period_only'] == result['period_only']


@async_test
async def test_partial_master_and_existing_memory_token_reuse(tmp_path):
    token_store = KisNightTokenStore()
    token_store.remember(TOKEN.decode().split('"')[3], ('synthetic-application-key', 'synthetic-secret-binding'),
                         {'expires_in': 4000}, PROBE_CLOCK - timedelta(minutes=3))
    wire = MockWire(responses={'master': (200, master(('KOSDAQ150',)), 0)})
    plan = plan_at(tmp_path, token_store=token_store)
    assert 'auth' not in plan.slots and len(plan.slots) == 7
    result = await collect(tmp_path, wire, plan, token_store=token_store)
    assert len(wire.calls) == 4 and set(result['observations']) == {'KOSDAQ150'}
    assert result['coverage']['KOSPI200:D'] == 'KIS_NIGHT_CONTRACT_UNAVAILABLE'


@async_test
@pytest.mark.parametrize('outcome', ['401', '403', '429', 'timeout', 'late', 'bad_auth'])
async def test_provider_halt_cutoff_or_auth_error_never_spends_following_slots(tmp_path, outcome):
    responses = {
        **{str(status): {'KOSPI200:D': (status, b'{}', 0)} for status in (401, 403, 429)},
        'timeout': {'KOSPI200:D': (None, None, 601)},
        'late': {'KOSPI200:D': (200, sample('KOSPI200'), 601)},
        'bad_auth': {'auth': (200, b'{"msg_cd":"EGW_ERROR"}', 0)},
    }
    wire = MockWire(responses=responses[outcome])
    result = await collect(tmp_path, wire, plan_at(tmp_path))
    assert not result['observations']
    assert len(wire.calls) == (2 if outcome == 'bad_auth' else 3)
    assert result['physical_http'] == len(result['attempts']) == len(wire.calls)
    if outcome.isdecimal():
        assert all(result['coverage'][slot] == NOT_DISPATCHED_PROVIDER_STOP for slot in FULL_SLOTS[3:])
        assert result['attempts'][-1]['http_status'] == int(outcome)
        assert result['attempts'][-1]['status'] == f'HTTP_{outcome}_PROVIDER_STOP'
    elif outcome == 'bad_auth':
        assert result['coverage']['auth'] == 'KIS_NIGHT_AUTH_PROVIDER_ERROR'
    else:
        assert result['coverage']['KOSPI200:D'] == 'KIS_NIGHT_RECEIVED_AFTER_CUTOFF'
        # The late original can be replayed using a newly frozen cutoff.
        probe = plan_at(tmp_path)
        assert 'KOSPI200:D' in probe.slots
        assert 'KOSPI200:D' not in probe.cache_keys


@async_test
async def test_changed_body_is_not_readmitted_or_rescheduled_after_freeze(tmp_path):
    from app.services.kis_night_collection import KisNightCustodyError

    wire = MockWire()
    result = await collect(tmp_path, wire, plan_at(tmp_path))
    later = MockWire(at=PROBE_CLOCK + timedelta(minutes=20))
    frozen = plan_at(tmp_path, at=later.clock())
    source = next(row for row in result['admissions'] if row['slot'] == 'KOSPI200:D')
    path = tmp_path / source['body_path']
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + (b'X' if raw[-1:] != b'X' else b'Y'))
    with pytest.raises(KisNightCustodyError, match='KIS_NIGHT_RAW_HASH_CHANGED') as failure:
        await collect(tmp_path, later, frozen)
    assert not later.calls
    assert failure.value.receipt['classification'] == 'INTEGRITY'


@async_test
async def test_unknown_master_or_no_configured_cache_cannot_mint_source(tmp_path):
    wire = MockWire(responses={'master': (200, b'invalid ZIP', 0)})
    result = await collect(tmp_path, wire, plan_at(tmp_path))
    assert len(wire.calls) == 1
    assert result['coverage']['master'] == 'KIS_MASTER_INVALID'
    assert result['observations'] == {}
    assert result['admissions'] == [] and len(result['originals']) == 1


@async_test
async def test_receipt_write_failure_does_not_admit_price_or_erase_sibling(tmp_path, monkeypatch):
    from app.services import kis_night_collection as collection

    original_write = collection.durable_bytes

    def failed_write(path, content, **kwargs):
        if path.name.startswith('receipt-') and path.parent.parent.name == 'quotes':
            raise OSError(errno.ENOSPC, 'synthetic sensitive path')
        return original_write(path, content, **kwargs)

    monkeypatch.setattr(collection, 'durable_bytes', failed_write)
    wire = MockWire()
    with pytest.raises(collection.KisNightCustodyError, match='KIS_NIGHT_ARTIFACT_WRITE_FAILED') as failure:
        await collect(tmp_path, wire, plan_at(tmp_path))
    assert [call['slot'] for call in wire.calls] == ['master', 'auth', 'KOSPI200:D']
    receipt = failure.value.receipt
    assert (receipt['classification'], receipt['artifact_role'], receipt['errno']) == ('STORAGE', 'CACHE_RECEIPT', errno.ENOSPC)
    assert receipt['physical_attempt']['http_status'] == 200 and 'sensitive' not in str(receipt)
    assert len(list((tmp_path/'master').glob('receipt-*'))) == 1
    assert list((tmp_path/'quotes').glob('*/body-*')) and not list((tmp_path/'quotes').glob('*/receipt-*'))
    assert set(plan_at(tmp_path, at=wire.clock()).cache_keys) == {'master'}


@async_test
async def test_bounded_stream_receives_no_large_raw():
    from app.services.kis_night_collection import NightRequest

    async def reply(request):
        return httpx.Response(200, content=b'x' * (513 * 1024))

    async with httpx.AsyncClient(transport=NightDispatchTransport(httpx.MockTransport(reply)), trust_env=False) as client:
        request = NightRequest('KOSPI200:D', 'GET', 'https://invalid.example.test/never-live')
        result = await execute_kis_night_request(client, request, lambda: PROBE_CLOCK)
    assert result.status == 200 and result.body is None
    assert result.error == 'BODY_SIZE_LIMIT_EXCEEDED'


def test_registered_synthetic_product_allocates_three_slots_without_new_provider_setup(tmp_path, monkeypatch):
    from app.services.night_futures_product_scope import PRODUCT_METADATA

    registered = replace(PRODUCT_METADATA['KOSDAQ150'], fact_id='market:night_futures:fixture')
    monkeypatch.setitem(PRODUCT_METADATA, 'SYNTHETIC_INDEX', registered)
    plan = plan_at(tmp_path)
    assert len(plan.slots) == 11
    assert {slot.rsplit(':', 1)[-1] for slot in plan.slots if slot.startswith('SYNTHETIC_INDEX:')} == {
        'D', 'W', 'M'
    }
    assert plan.slots.count('auth') == plan.slots.count('master') == 1


@async_test
async def test_legacy_day_frozen_plan_decodes_but_cannot_enter_collection(tmp_path):
    plan = plan_at(tmp_path).to_wire()
    slots = [*plan['slots'][:4], 'KOSPI200:DAY', 'KOSDAQ150:DAY', *plan['slots'][4:]]
    with pytest.raises(ValueError, match='KIS_NIGHT_PLAN_INVALID'):
        NightPlan.from_wire(dict(plan, slots=slots))
    legacy = NightPlan.from_wire(dict(plan, contract=LEGACY_PLAN_CONTRACT, slots=slots))
    assert legacy.legacy and legacy.to_wire()['slots'] == slots
    wire = MockWire()
    with pytest.raises(ValueError, match='KIS_NIGHT_LEGACY_PLAN_REPLAY_ONLY'):
        await collect(tmp_path, wire, legacy)
    assert wire.calls == []
