"""Exercise the real prepared common runner with isolated exact Source and raw model fixtures."""

import asyncio
from dataclasses import asdict
from datetime import datetime
import json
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


@pytest.mark.parametrize(('market','personalized'), [('kr',True),('us',False)])
def test_exact_owner_routes_to_common_model_validate_render(tmp_path, monkeypatch, market, personalized):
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
    frame = transport(market, ticker, with_holder=personalized)
    scope = frame['request_scope']
    at = datetime.fromisoformat(scope['analysis_as_of'])
    scope.update(run_id='MODEL_TEST_'+market.upper(), provider_caps=CAPS, max_http=sum(CAPS.values()),
                 kiwoom_lane_start_sequence=0)
    scope['execution_window']['completed_session'] = registration.completed_clock(market, at)['target']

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
        assert 'synthetic independent analysis' not in path.read_text()
    if personalized:
        finding = result['holder']['finding']
        assert result['holder']['disposition'] == 'CONSUMED' and finding == messages[1]['personal_holder']
        assert finding['company_text_sha256'] == messages[1]['content_sha256']
    else:
        assert result['holder'] is None and 'personal_holder' not in messages[1]
