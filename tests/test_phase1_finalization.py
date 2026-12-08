"""Exercise the regular VALIDATE → RENDER boundary without a worker or an external owner."""
import asyncio
from contextvars import copy_context
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import production_runtime_bridge as runtime
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.unified_runtime_v2 import CONTRACT, STAGES
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_step2_quality_summary import _detail


@pytest.fixture
def regular(monkeypatch):
    subject, run, market = 'AAA', 'execution', 'us'
    counts = dict(snapshot=0, owner=0, restored=0, stocks=0)
    markets = {'us': {'packet': {'market_context': {'session': {'latest_completed_regular_session_date': '2026-11-30'}}}}}
    source = dict(prepared={}, stocks={}, markets=markets)
    binding = dict(include_summary=True, run_id=run, market=market, source_generation='source',
                   consumed_source_sha256=digest(source), cohort_sha256='cohort',
                   cutoff='2026-12-01T08:10:00+09:00', message_ids=['MARKET_US','SUMMARY_US',subject])
    snapshot = dict(child_binding=binding, collection=dict(market=market, monitoring_input=deepcopy(source),
        production_envelope=dict(generation_id=run, subjects=[subject])))
    pin = digest(snapshot)
    def owner_check(owner):
        counts['owner'] += 1
    cohort = SimpleNamespace(sha256='cohort',run_id=run,verify_source_owner=owner_check,limitation_subjects=())
    session = object.__new__(ProductionMonitoringSession)
    session.market,session.gen,session.source_gen=market,run,'source'
    session._frozen_cohort=cohort
    owned = deepcopy(source)
    session._cohort_source_owner=SimpleNamespace(source=lambda market: deepcopy(owned))
    session._manual_source_owner=session._native_owner_parent=None
    session.source=deepcopy(source)
    session.fresh_stocks,session.prepared,session.projected={}, {},deepcopy(markets)
    session.limitation_subjects=set()
    bridge=object.__new__(runtime.ProductionRuntimeBridgeV1)
    bridge._native_owner_parents={}
    bridge.child_binding=deepcopy(binding)
    bridge.child=SimpleNamespace(plan=SimpleNamespace(cohort=cohort))
    bridge.execution_profile=SOL_HIGH_V1
    budget=SimpleNamespace(plan=SimpleNamespace(cohort=cohort))
    bridge.model=SimpleNamespace(call_budget=budget)
    def original_snapshot():
        counts['snapshot'] += 1
        return deepcopy(snapshot)
    def restore(s,r):
        counts['restored'] += 1
        for _ in range(10):
            s._verify_native_source()
    bridge.snapshot=original_snapshot
    bridge._new_session=lambda r,d:(session,bridge._validate_stage_source(r))
    bridge._restore_upstream=restore
    def market_item(s):
        return dict(message_id='MARKET_US',generation_id=s.gen,plan_sha256='market-plan',text='시장')
    bridge._render_market=market_item
    def stock_item(s,t,*args,**kwargs):
        counts['stocks'] += 1
        return dict(_detail(t,s.gen),text='준비한 원문 📈\n')
    monkeypatch.setattr(runtime,'stock_message',stock_item)
    priors = {s:dict(stage=s,runtime_contract=CONTRACT,status='PASS',request_sha256=digest(s),
        generation_id=run,snapshot_sha256=pin,run_id=run,output={},errors=[]) for s in STAGES[:5]}
    priors['B2']['output']={'rows':{subject:{}}}
    req=dict(contract=CONTRACT,stage='VALIDATE',snapshot=snapshot,snapshot_sha256=pin,
        inputs=priors,run_id=run,configuration_sha256=digest(binding))
    return SimpleNamespace(bridge=bridge,session=session,req=req,counts=counts,owned=owned,budget=budget)


def both(f,tmp_path,alter=None):
    async def execute():
        result=await f.bridge.stage(f.req,tmp_path/'validate')
        rr=dict(f.req,stage='RENDER',inputs=dict(f.req['inputs'],VALIDATE=result.model_dump(mode='json')))
        if alter:
            alter(rr)
        return result,await f.bridge.stage(rr,tmp_path/'render')
    return asyncio.run(execute())


def test_render_fast_path_matches_regular_messages_and_revalidates_source(regular,tmp_path):
    f=regular
    f.bridge._session=lambda *args:pytest.fail('full session restore in RENDER')
    valid,result=both(f,tmp_path)
    messages=result.output['messages']
    assert [m['message_id'] for m in messages]==['MARKET_US','SUMMARY_US','AAA']
    assert messages==valid.output['prepared_bundle']['messages']
    assert digest(messages)==valid.output['content_sha256']
    assert messages[-1]['text']=='준비한 원문 📈\n'
    assert all(m['NO_SEND'] and m['telegram_parts']==[m['text']] for m in messages)
    assert f.counts==dict(snapshot=2,owner=2,restored=1,stocks=1)


@pytest.mark.parametrize('field',['validate_pin','prior_b2','options','include_summary','source','generation','summary','omissions','text'])
def test_render_rejects_tampered_chain(regular,tmp_path,field):
    def alter(r):
        v=r['inputs']['VALIDATE']; bundle=v['output']['prepared_bundle']
        if field=='validate_pin': v['request_sha256']='f'*64
        elif field=='prior_b2': r['inputs']['B2']['output']['rows']['AAA']['new']=1
        elif field=='options': regular.bridge._retained_kr_ecos_body='changed'
        elif field=='include_summary': regular.bridge.child_binding['include_summary']=False
        elif field=='source':
            r['snapshot']=deepcopy(r['snapshot']);r['snapshot']['collection']['monitoring_input']['stocks']['extra']=True
        elif field=='generation': v['generation_id']='wrong'
        elif field=='summary': bundle['messages'][1]['summary_binding']['cutoff']='wrong'
        elif field=='omissions': bundle['omissions']={'AAA':{}}
        else: bundle['messages'][-1]['text']='changed'
    with pytest.raises(ValueError):
        both(regular,tmp_path,alter)


@pytest.mark.parametrize('field',['source','fresh_stocks','prepared','projected','owner'])
def test_closing_source_and_private_views_verified_before_bundle(regular,tmp_path,field):
    f=regular
    original=f.bridge._restore_upstream
    def mutate(s,r):
        original(s,r)
        (f.owned if field=='owner' else getattr(s,field))['damage']=True
    f.bridge._restore_upstream=mutate
    with pytest.raises(ValueError):
        asyncio.run(f.bridge.stage(f.req,tmp_path/'validate'))
    assert not hasattr(f.bridge,'_validated_render_sha256') and not (tmp_path/'validate/response.json').exists()


def test_local_proof_expires_and_excludes_model_or_async_work(regular):
    s=regular.session
    async def run():
        copied=[]
        def work():
            assert s._active_local_read() is not None
            assert object.__new__(type(s))._active_local_read() is None
            with pytest.raises(ValueError,match='scope'):
                s._validated_local_result(dict(regular.req, configuration_sha256='f'*64),lambda:None)
            with pytest.raises(ValueError,match='dispatch'):
                s.verify_model_build('CORE',{})
            copied.append(copy_context())
        s._validated_local_result(regular.req,work)
        assert copied[0].run(s._active_local_read) is None
        with pytest.raises(ValueError,match='async_finalization'):
            s._validated_local_result(regular.req,lambda:asyncio.sleep(0))
        with pytest.raises(ValueError,match='scope'):
            s._validated_local_result(dict(regular.req,stage='B2'),work)
        assert s._active_local_read() is None
    asyncio.run(run())


def test_regular_capture_failure_records_supplement_limit_before_original_b2(regular, tmp_path, monkeypatch):
    from app.services import stock_render_context
    from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1

    ticker = 'AAA'
    slot = SimpleNamespace(slot_id=digest('slot'), subjects=(ticker,), stage='B2')
    events = []
    bridge = regular.bridge
    request = dict(regular.req, stage='B2', inputs={k: v for k, v in regular.req['inputs'].items() if k != 'B2'})
    collection = bridge._validate_stage_source(request)
    session = SimpleNamespace(
        ordinary_subjects=lambda: (ticker,), limitation_subjects=set(), unissued={},
        market='us', gen=regular.session.gen, source_gen=regular.session.source_gen,
        fresh_stocks={ticker: {}}, cores={ticker: {}}, arows={ticker: {}}, brows={ticker: {}},
        projected=regular.session.projected, b2_request=lambda subject: {'ticker': subject},
    )
    bridge._session = lambda *args: (session, collection)
    bridge.model.call_budget = SimpleNamespace(
        slots=[slot], plan=SimpleNamespace(slots=[slot]), bound={}, attempts={}, exhausted=set(),
        b2_retry_policy=dict(policy=ALL_MODEL_STAGE_ONE_RETRY_V1, slot_dependencies={}),
        bind_stage=lambda *args: {'slot_id': slot.slot_id},
        record_acceptance=lambda *args, **kwargs: events.append('accepted'),
    )

    def authorize(*args, **kwargs):
        events.append('authorized')
        return SimpleNamespace(request_sha256=digest('request'), model_dump=lambda **kwargs: {})

    def unavailable(*args, **kwargs):
        events.append('capture')
        raise OSError('offline fixture')

    async def issue(*args, **kwargs):
        events.append('issue')
        return {'attempts': [{'raw_sha256': digest('reply')}]}

    monkeypatch.setattr(runtime, 'authorize_b2', authorize)
    monkeypatch.setattr(runtime.canonical_b2, 'provider_payload', lambda *args, **kwargs: {})
    monkeypatch.setattr(stock_render_context, 'persist_render_context', unavailable)
    monkeypatch.setattr(runtime, 'execute_b2', issue)
    result = asyncio.run(bridge.stage(request, tmp_path / 'b2'))
    assert events == ['authorized', 'capture', 'issue', 'accepted']
    assert result.output['render_context_unavailable'] == {ticker: 'BASE_RENDER_INPUT_UNAVAILABLE'}
    assert list(result.output['rows']) == [ticker]
    assert result.output['retained_context_index_sha256']
