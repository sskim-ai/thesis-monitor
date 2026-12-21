import asyncio
import httpx
import pytest
from app.services import kiwoom_global_lane as lane
from app.services.selected_source_dispatch import _selected_kiwoom_wire
from app.services.unified_live_source_transport import SourceSafetyStop
from app.services.campaign_runtime_cap import apply_runtime_event


def test_unconfigured_direct_slot_does_not_dispatch(monkeypatch):
    class Offline:
        async def handle_async_request(self,request):
            pytest.fail("unprotected direct dispatch")
    monkeypatch.setattr(lane, 'configured_lane', lambda:None)
    with pytest.raises(SourceSafetyStop, match="lane_required"):
        asyncio.run(_selected_kiwoom_wire(Offline(),httpx.Request("POST","https://api.kiwoom.com/api/dostk/sect")))


def test_shared_sequence_cannot_back_two_physical_attempts():
    state = dict(pending={k:dict(provider='kiwoom') for k in 'abc'},
                 attempts={k:{} for k in 'abc'})
    def attach(which, generation, seq):
        proof=dict(route='NATIVE_RPC', generation=generation,sequence=seq,physical_entered_monotonic=100.0)
        apply_runtime_event(state,'PHYSICAL_DISPATCH',dict(attempt_id=which,kiwoom_lane=proof),{})
    attach('a','g',5)
    with pytest.raises(ValueError,match='REUSED'):
        attach('b','g',5)
    assert not state['pending']['b'].get('transport_entered')
    attach('b','g',6)
    attach('c','h',5)


def test_selected_owner_without_slot_neither_reserves_nor_sends(tmp_path):
    from tests.test_c22ai_runtime_cap import ledger
    from app.services.campaign_runtime_cap import MeteredAsyncTransport
    journal = ledger(tmp_path.resolve())
    transport = MeteredAsyncTransport(binding=journal.worker_binding(), market='kr', phase='SOURCE',
        owner='SelectedSourceDispatcher', inner=httpx.MockTransport(lambda req: pytest.fail('no wire')))
    with pytest.raises(ValueError, match='LANE_RECEIPT_REQUIRED'):
        asyncio.run(transport.handle_async_request(httpx.Request('POST','https://wire.test/chart')))
    assert journal.state()['http_total']==0


def test_uncapped_selected_kiwoom_is_rejected_before_logical_intent():
    from types import SimpleNamespace as Box
    from app.services.selected_source_dispatch import SelectedSourceDispatcher
    parent=Box(_require_current=lambda:None,run_ledger=Box(identity={},before_http=lambda **k:pytest.fail('unexpected intent')),
               plan=Box(descriptors=[Box(logical_request_id='kr-index',provider='kiwoom')]))
    with pytest.raises(SourceSafetyStop,match='runtime_cap_required'):
        asyncio.run(SelectedSourceDispatcher.execute(parent,'kr-index',transport=None))


def test_repeated_slot_is_denied_across_fresh_transport_and_cold_read(tmp_path):
    from tests.test_c22ai_runtime_cap import ledger
    from app.services.campaign_runtime_cap import MeteredAsyncTransport, RuntimeCap
    binding = ledger(tmp_path.resolve()).worker_binding()
    calls = []
    def send(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"return_code": 0})
    def invoke(role, path):
        transport = MeteredAsyncTransport(binding=binding, market="kr", phase="SOURCE",
            owner="SelectedSourceDispatcher", inner=httpx.MockTransport(send))
        proof = dict(route=role, generation="g", sequence=51, physical_entered_monotonic=100.0)
        return asyncio.run(transport.handle_async_request(
            httpx.Request("POST", "https://wire.test/" + path, json={}), kiwoom_lane=proof))
    assert invoke("DIRECT", "market").status_code == 200
    with pytest.raises(ValueError, match="REUSED"):
        invoke("NATIVE_RPC", "chart")
    assert calls == ["/market"]
    state = RuntimeCap(binding).state()
    assert state["total"] == 1 and not state["pending"]
    assert sum(bool(a.get("transport_entered")) for a in state["attempts"].values()) == 1
    assert state["first_external_failure"] is None and not state["stopped_providers"]


@pytest.mark.parametrize("status", [429, 200])
def test_invalid_kiwoom_response_halts_slot_and_preserves_http_status(tmp_path, monkeypatch, status):
    from tests.test_c22ai_runtime_cap import ledger
    from tests.test_selected_kiwoom_physical_lane import Slots
    from app.services.campaign_runtime_cap import MeteredAsyncTransport, RuntimeCap
    slots = Slots()
    monkeypatch.setattr(lane, "configured_lane", lambda: slots)
    binding = ledger(tmp_path.resolve()).worker_binding()
    calls = []
    def reject(request):
        calls.append(request.url.path)
        return httpx.Response(status, content=b"invalid", request=request)
    transport = MeteredAsyncTransport(binding=binding, market="us", phase="SOURCE",
        owner="SelectedSourceDispatcher", inner=httpx.MockTransport(reject))
    def run():
        return asyncio.run(_selected_kiwoom_wire(transport, httpx.Request("POST","https://wire.test/test")))
    if status == 200:
        with pytest.raises(ValueError):
            run()
    else:
        assert run().status_code == status
    assert calls == ["/test"] and len(slots.entries) == 1 and slots.entries[0]["stopped"]
    state = RuntimeCap(binding).state()
    assert state["total"] == 1 and not state["pending"]
    attempt, = state["attempts"].values()
    assert attempt["status"] == status and attempt["kiwoom_lane"]["sequence"] == 1
