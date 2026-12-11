"""P1: plan a master renewal before its existing collection cutoff expires.

All transport is synthetic. Old originals and plan wire formats stay unchanged.
"""
import asyncio
from datetime import timedelta

import pytest

from app.services import kis_night_collection as owner
from app.services.kis_night_rest import MAX_MASTER_AGE
from tests.test_kis_night_collection import (
    CONFIG, FULL_SLOTS, PROBE_CLOCK, MockWire, collect, master, plan_at,
)


def retain_master(cache, received):
    response = owner.NightResponse(200, master(), received, received)
    return owner._retain(cache, owner._master_request(), response,
                         evidence='SYNTHETIC', secret_values=())[0]


def test_expiring_during_collection_adds_master_before_freeze(tmp_path):
    receipt_at = PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=3.740298)
    original = retain_master(tmp_path, receipt_at)
    old = plan_at(tmp_path)
    assert old.slots == FULL_SLOTS[1:]
    assert old.cache_keys == {'master': original}
    revised = plan_at(tmp_path, master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    assert revised.slots == FULL_SLOTS
    assert revised.cache_keys == {}
    assert revised.as_of == old.as_of and revised.session == old.session
    assert owner.NightPlan.from_wire(revised.to_wire()) == revised
    assert set(revised.to_wire()) == set(old.to_wire())


@pytest.mark.parametrize('offset,renew', [(-1, False), (0, False), (1, True)])
def test_four_day_inclusive_boundary_unchanged(tmp_path, offset, renew):
    received = PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=10)
    retain_master(tmp_path, received)
    horizon = received + MAX_MASTER_AGE + timedelta(microseconds=offset)
    plan = plan_at(tmp_path, master_reuse_until=horizon)
    assert ('master' in plan.slots) is renew


def test_future_horizon_never_admits_future_receipt(tmp_path):
    retain_master(tmp_path, PROBE_CLOCK + timedelta(seconds=1))
    plan = plan_at(tmp_path, master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    assert plan.slots == FULL_SLOTS and plan.cache_keys == {}


def test_network_off_keeps_read_only_as_of_cache(tmp_path):
    original = retain_master(tmp_path, PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=3))
    plan = plan_at(tmp_path, network_allowed=False,
                   master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    assert plan.slots == () and plan.cache_keys == {'master': original}


def aged_complete_cache(tmp_path):
    wire = MockWire()
    asyncio.run(collect(tmp_path, wire, plan_at(tmp_path)))
    at = wire.clock() + timedelta(seconds=1)
    for path in (tmp_path / 'master').glob('receipt-*.json'):
        path.unlink()  # Synthetic fixture only, never a preserved provider original.
    retain_master(tmp_path, at - MAX_MASTER_AGE + timedelta(seconds=3))
    return at


def test_complete_cache_needs_no_new_master_or_http(tmp_path):
    at = aged_complete_cache(tmp_path)
    plan = plan_at(tmp_path, at=at, master_reuse_until=at + timedelta(minutes=15))
    assert not plan.slots and len(plan.cache_keys) == 7
    result = asyncio.run(owner.collect_kis_night(plan, execute=None, cache_directory=tmp_path,
        settings=CONFIG, clock=lambda: at, cutoff=at))
    assert result['physical_http'] == 0
    assert set(result['observations']) == {'KOSPI200', 'KOSDAQ150'}


def test_partial_cache_must_not_carry_old_contract_quotes_after_renewal(tmp_path):
    at = aged_complete_cache(tmp_path)
    partial = plan_at(tmp_path, at=at)
    (tmp_path / partial.cache_keys['KOSPI200:D']).unlink()
    revised = plan_at(tmp_path, at=at, master_reuse_until=at + timedelta(minutes=15))
    assert revised.slots == FULL_SLOTS
    assert revised.cache_keys == {}


def test_existing_valid_token_avoids_unnecessary_auth_slot(tmp_path):
    retain_master(tmp_path, PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=3))
    token = owner.KisNightTokenStore()
    token.remember('synthetic-token', owner._credentials(CONFIG), {'expires_in': 4000}, PROBE_CLOCK)
    plan = plan_at(tmp_path, token_store=token,
                   master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    assert plan.slots == tuple(s for s in FULL_SLOTS if s != 'auth')


def test_renewal_failure_is_actual_coverage_not_faked_success(tmp_path):
    retain_master(tmp_path, PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=3))
    plan = plan_at(tmp_path, master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    wire = MockWire(responses={'master': (200, b'invalid ZIP', 0)})
    result = asyncio.run(collect(tmp_path, wire, plan))
    assert result['physical_http'] == 1 and result['observations'] == {}
    assert result['coverage']['master'] == 'KIS_MASTER_INVALID'
    assert [x['slot'] for x in wire.calls] == ['master']


def test_renewal_uses_existing_frozen_slots_and_collection_deadline(tmp_path):
    retain_master(tmp_path, PROBE_CLOCK - MAX_MASTER_AGE + timedelta(seconds=3))
    plan = plan_at(tmp_path, master_reuse_until=PROBE_CLOCK + timedelta(minutes=15))
    wire = MockWire()
    result = asyncio.run(collect(tmp_path, wire, plan))
    assert result['physical_http'] == len(plan.slots) == 8
    assert set(result['observations']) == {'KOSPI200', 'KOSDAQ150'}
    assert result['coverage']['master'] == 'CAPTURED'


def test_opening_passes_its_existing_cutoff_without_new_time_contract(tmp_path, monkeypatch):
    from tests.test_preopen_kis_night_rest import AT, OpeningWire, run
    from types import SimpleNamespace
    monkeypatch.setattr('app.services.research_artifact_budget.os.statvfs',
                        lambda _: SimpleNamespace(f_bavail=20 * 1024**3, f_frsize=1))
    captured = []
    prepare = owner.prepare_kis_night

    def record(**kwargs):
        captured.append(kwargs)
        return prepare(**kwargs)

    monkeypatch.setattr(owner, 'prepare_kis_night', record)
    run(tmp_path, OpeningWire())
    assert captured[0]['as_of'] == AT
    assert captured[0]['master_reuse_until'] == AT + timedelta(minutes=15)
    captured.clear()
    run(tmp_path, OpeningWire(at=AT + timedelta(minutes=1)), network=False)
    assert captured[0]['master_reuse_until'] == captured[0]['as_of']
