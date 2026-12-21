import asyncio
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os

import httpx
import pytest

from app.services import kiwoom_global_lane as lane
from app.services.campaign_runtime_cap import apply_runtime_event
from app.services.selected_source_dispatch import _selected_kiwoom_wire
from app.services.unified_live_source_transport import SourceSafetyStop


def request(path="/api/dostk/sect"):
    return httpx.Request("POST", "https://api.kiwoom.com" + path, json={})


def run_async(test):
    @wraps(test)
    def invoke(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return invoke


class Wire:
    def __init__(self, *statuses):
        self.statuses = iter(statuses or (200,))
        self.proofs = []

    async def handle_async_request(self, request, *, kiwoom_lane=None):
        self.proofs.append(kiwoom_lane)
        code = next(self.statuses)
        if isinstance(code, Exception):
            raise code
        return httpx.Response(code, json={"return_code": 0}, request=request)


class Slots:
    def __init__(self):
        self.entries = []

    @asynccontextmanager
    async def slot(self):
        value = dict(generation="g", sequence=len(self.entries) + 1, stopped=False)
        self.entries.append(value)
        try:
            yield value
        except BaseException:
            value["stopped"] = True
            raise


@pytest.mark.parametrize("path", ["/api/dostk/sect","/api/dostk/stkinfo","/api/us/mrkcond","/oauth2/token"])
@run_async
async def test_parent_only_wire_exactly_one_lane_slot(monkeypatch,path):
    slots,wire = Slots(),Wire()
    monkeypatch.setattr(lane,"configured_lane",lambda:slots)
    response=await _selected_kiwoom_wire(wire,request(path))
    assert response.status_code==200 and len(slots.entries)==1
    assert wire.proofs[0]["route"]=="DIRECT" and wire.proofs[0]["sequence"]==1


@run_async
async def test_bounded_retry_uses_another_lane_and_keeps_status(monkeypatch):
    slots,wire=Slots(),Wire(503,200)
    monkeypatch.setattr(lane,"configured_lane",lambda:slots)
    assert (await _selected_kiwoom_wire(wire,request(),retryable_response=True)).status_code==503
    assert (await _selected_kiwoom_wire(wire,request(),retryable_response=True)).status_code==200
    assert [x["sequence"] for x in wire.proofs]==[1,2]
    assert all(not x["stopped"] for x in slots.entries)


@run_async
async def test_persistent_stop_preserves_429_and_transport_error(monkeypatch):
    slots,wire=Slots(),Wire(429,httpx.ConnectError("mock connection"))
    monkeypatch.setattr(lane,"configured_lane",lambda:slots)
    assert (await _selected_kiwoom_wire(wire,request(),retryable_response=True)).status_code==429
    with pytest.raises(httpx.ConnectError):
        await _selected_kiwoom_wire(wire,request())
    assert all(x["stopped"] for x in slots.entries)


@run_async
async def test_native_rpc_requires_existing_locked_exact_child(monkeypatch):
    import hashlib
    with TemporaryDirectory() as temp:
        root=Path(temp).resolve()
        lock=root/"lane.lock"
        lock.touch(mode=0o600)
        lane._atomic(root/"activation.json",dict(protocol=lane.PROTOCOL,generation="g",boot_identity="b",
            implementation_sha256=hashlib.sha256(Path(lane.__file__).read_bytes()).hexdigest()))
        lane._atomic(root/"state.json",dict(protocol=lane.PROTOCOL,generation="g",boot_identity="b",
            in_flight=False,halted=False,sequence=6,pid=0,last_end=None))
        active=lane.GlobalKiwoomLane(root,boot=lambda:"b")
        wire=Wire()
        monkeypatch.setattr(lane,"configured_lane",lambda:active)
        with pytest.raises(SourceSafetyStop,match="lane_not_held"):
            await _selected_kiwoom_wire(wire,request(),native_pid=os.getpid())
        assert not wire.proofs
        async with active.slot():
            with pytest.raises(SourceSafetyStop,match="owner_unverified"):
                await _selected_kiwoom_wire(wire,request(),native_pid=os.getpid()+1)
            await _selected_kiwoom_wire(wire,request(),native_pid=os.getpid())
            assert wire.proofs[0]["route"]=="NATIVE_RPC" and wire.proofs[0]["sequence"]==7
        assert json.loads((root/"state.json").read_bytes())["sequence"]==7


def test_physical_lane_evidence_is_optional_for_retained_and_other_providers():
    state=dict(pending={"a": dict(provider="kiwoom"),"b": dict(provider="kis")},attempts={"a":{},"b":{}})
    proof=dict(route="DIRECT",generation="original",sequence=3,physical_entered_monotonic=100.0)
    apply_runtime_event(state,"PHYSICAL_DISPATCH",dict(attempt_id="a",kiwoom_lane=proof),{})
    with pytest.raises(ValueError,match="PHYSICAL_KIWOOM_LANE_RECEIPT_INVALID"):
        apply_runtime_event(state,"PHYSICAL_DISPATCH",dict(attempt_id="b",kiwoom_lane=proof),{})
    apply_runtime_event(state,"PHYSICAL_DISPATCH",dict(attempt_id="b"),{})
    assert state["attempts"]["a"]["kiwoom_lane"]==proof and "kiwoom_lane" not in state["attempts"]["b"]
