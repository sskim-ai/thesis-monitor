"""Exercise the real prepared common runner with isolated exact Source and raw model fixtures."""

import asyncio
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import socket
import sqlite3

import pytest

from app.config import Settings
from app.jobs import exact_research as runtime
from app.services import prospective_class_c_owner as registration
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1
from app.services.production_model_profile import SolHighCallBudget
from app.services.production_model_transport import OfficialProductionModelTransport
from app.services.research_no_send_run import PreparedResearchBridge
from app.services.unified_market_run import Clock
from app.services.unified_run_artifacts import durable_json
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_c22bf_timeout import FixtureWorker
from tests.test_c22y_sol_high_contract import qualify_fixture
from tests.test_exact_research_runtime import transport
from tests.test_official_codex_shadow_transport import invocation


@pytest.mark.parametrize(('market','action'), [('kr','HOLD'),('kr','REDUCE'),('us','ADD'),('us',None)])
def test_exact_owner_routes_to_common_model_validate_render(tmp_path, monkeypatch, market, action):
    from app.services import research_artifact_budget as artifacts
    from tests import exact_research_fixture
    from tests.test_exact_research_source import CAPS

    def deny(*args, **kwargs):
        raise AssertionError('market wire, operations DB and model process must stay offline')
    for owner, name in ((socket.socket,'connect'),(socket.socket,'connect_ex'),(sqlite3,'connect'),
                        (asyncio,'create_subprocess_exec')):
        monkeypatch.setattr(owner,name,deny)
    disk = artifacts.os.statvfs
    def fixture_free_space(path):
        fields = list(disk(path))
        fields[4] = max(fields[4], (artifacts.FREE_GUARD + artifacts.WORK_CAP)//fields[1]+1)
        return artifacts.os.statvfs_result(fields)
    monkeypatch.setattr(artifacts.os,'statvfs',fixture_free_space)
    ticker = 'XACT' if market == 'us' else '123456'
    personalized=action is not None
    frame = transport(market, ticker, with_holder=personalized)
    scope = frame['request_scope']
    envelope=None
    if personalized and market=='us':
        # Original Stock receipt and normalized envelope were produced by the
        # MCP's actual accept_handoff / bound_common_holder_context boundaries.
        fixture=json.loads((Path(__file__).parent/'fixtures/exact_research_full_stock_context.json').read_bytes())
        ticker=fixture['holder_context']['context']['instrument']['ticker']
        scope['ticker']=ticker
        frame['stock_reference']=fixture['stock_receipt']
        frame['holder_context']=fixture['holder_context']
        frame['holder_context']['context']['analysis_as_of']=scope['analysis_as_of']
        frame['holder_context']['sha256']=digest(frame['holder_context']['context'])
        envelope=dict(payload=frame['holder_context']['context'],sha256=frame['holder_context']['sha256'])
        scope.update(stock_receipt_sha256=digest(frame['stock_reference']),context_sha256=envelope['sha256'])
    elif personalized and action=='REDUCE':
        frame['holder_context']['context']['independent_analysis']['summary']=(
            'synthetic independent analysis: recent weakness and concentration favor a reduction review')
        frame['holder_context']['sha256']=digest(frame['holder_context']['context'])
        scope['context_sha256']=frame['holder_context']['sha256']
    at = datetime.fromisoformat(scope['analysis_as_of'])
    scope.update(run_id='MODEL_TEST_'+market.upper(), provider_caps=CAPS, max_http=sum(CAPS.values()),
                 kiwoom_lane_start_sequence=0)
    scope['execution_window']['completed_session'] = registration.completed_clock(market, at)['target']
    if personalized:
        from app.services.exact_research_holder_review import build_context
        from tests.test_exact_research_holder_review import reviewed_output
        from tests import production_entrypoint_wire_fixture as fixture_wire
        private=build_context(frame['holder_context'],frame['stock_reference'],ticker=ticker,
            completed_session=scope['execution_window']['completed_session'],analysis_as_of=scope['analysis_as_of'])
        original=fixture_wire.raw_schema_response
        def synthesize(schema):
            if set(schema.get('properties',{}))=={'review','rationale','counterevidence',
                    'stock_evidence_reviews','future_scenario_reviews'}:
                return reviewed_output(private,action)
            return original(schema)
        monkeypatch.setattr(fixture_wire,'raw_schema_response',synthesize)
    durable_json(tmp_path/'COMMON_TRANSPORT.json',frame,exclusive=True)
    if envelope is not None:
        durable_json(tmp_path/'ORIGINAL_HOLDER_ENVELOPE.json',envelope,exclusive=True)

    async def source(**kwargs):
        assert 'holder_context' not in kwargs['transport'] and 'stock_reference' not in kwargs['transport']
        fixture_directory = kwargs['directory']/'source'
        fixture_directory.mkdir()
        child, proof, ledger, cleanup = await asyncio.to_thread(exact_research_fixture.admitted_exact_child,
            fixture_directory, market, ticker, cutoff=at, transport=kwargs['transport'])
        durable_json(fixture_directory/'exact-research-admission.json', proof['research_scope'], exclusive=True)
        return child, proof, ledger, cleanup

    calls = []
    binding = qualify_fixture(invocation.__wrapped__(tmp_path/'fixture-native', monkeypatch))
    async def raw_worker(*args, **kwargs):
        return FixtureWorker('synthesize', calls)

    def adapter(*, settings, child, policy, artifact_root, ledger):
        model_root = artifact_root/'runtime'
        budget = SolHighCallBudget(plan=child.plan, approved_max_invocations=2*len(child.plan.slots),
            approved_plan_sha256=child.plan.sha256, run_ledger=ledger, b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,
            journal_path=model_root/'invocation-ledger'/child.plan.cohort.run_id/'events.jsonl')
        model = OfficialProductionModelTransport(binding=json.loads(json.dumps(asdict(binding), default=str)),
            runtime_root=model_root, execution_profile=SOL_HIGH_V1, call_budget=budget, cohort_source_owner=child.owner,
            worker_factory=raw_worker)
        return PreparedResearchBridge(child=child,settings=settings,model=model,clock=Clock())

    settings = Settings(_env_file=None, notification_dry_run=True, unified_snapshot_enabled=True,
        unified_snapshot_adapter_version='production-v1', unified_snapshot_runtime_contract='unified-query-time-snapshot-v2',
        unified_snapshot_live_delivery_authorized=False)
    result = asyncio.run(runtime.run_exact_research(frame, policy={'source':{'code_sha':'0'*40}},
        configuration_sha256=frame['configuration_sha256'], directory=tmp_path/'common',
        settings=settings, source_factory=source, adapter_factory=adapter))
    assert result['status'] == 'ACCEPTED_RESEARCH', result
    assert list(result['stage_proofs']) == list(runtime.RESEARCH_STAGES)
    assert [call['stage'] for call in calls] == ['MARKET','CORE','A','B','B2']
    assert result['accounting']['model_invocations'] == len(calls) and result['accounting']['financial_http'] == 0
    times = result['source_proof']['time_domains']
    assert datetime.fromisoformat(times['source_query_cutoff']) == at
    assert datetime.fromisoformat(times['business_availability_cutoff']) > at
    messages = result['rendered']['messages']
    assert [row['message_id'] for row in messages] == ['MARKET_'+market.upper(),scope['ticker']]
    assert not result['terminal']['normal_messages_sent']
    assert 'personal_holder' not in messages[0]
    for path in (tmp_path/'common'/'runtime').glob('**/approved-input/prompt.txt'):
        authorization=json.loads((path.parent.parent/'production-authorization.json').read_bytes())
        assert ('synthetic independent analysis' in path.read_text()) == (personalized and authorization['stage']=='B2')
    if personalized:
        finding = result['holder']['finding']
        assert result['holder']['disposition'] == 'CONSUMED' and finding == messages[1]['personal_holder']
        assert finding['company_text_sha256'] == messages[1]['content_sha256']
        assert finding['current']['action']==action
        assert finding['review']['state']==action
        assert finding['adjudication']['output']==reviewed_output(private,action)
        from app.services.exact_research_holder_review import enrich_context
        from app.services.new_buyer_request_owner import semantic_input
        request_file, = (tmp_path/'common').glob('unified-snapshot-runs/*/b2/*/request.json')
        request = json.loads(request_file.read_bytes())
        frozen_private = semantic_input(request)['personal_holder_context']
        expected_private = private
        if quantitative := frozen_private.get('quantitative_context'):
            expected_private = enrich_context(private, quantitative['reference_price'],
                selected_entry_scenario=quantitative['selected_entry_scenario'])
        assert frozen_private==expected_private
        assert finding['adjudication']['request_context_sha256']==digest(frozen_private)
        assert finding['adjudication']['b2_request_sha256']==digest(request)
        if private['projection']['context']['future_scenarios']:
            assert '미래 가정 1:' in finding['text']
            assert '미체결·체결 전 조건 실패 시 추가 거래는 없습니다.' in finding['text']
    else:
        assert result['holder'] is None and 'personal_holder' not in messages[1]
