import asyncio
from datetime import datetime
import json

import httpx
import pytest

from app.jobs import unified_market_snapshot as job
from app.services.analysis_topology import INTEGRATED, INTEGRATED_CONTRACT, research_stages
from app.services.investor_report import write_report_bundle
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.unified_run_artifacts import durable_json, load_json
from app.services.unified_snapshot_contract import digest
from tests.test_investor_report_delivery import authorized_mock_notifier, no_network  # noqa: F401
from tests.test_local_launchd_entry import code_pin, configuration

SESSION = '2026-12-11'


def completed_cycle(directory, market, *, status=TERMINAL, write_outer=True):
    generation = f'local-{market}-{SESSION}-consumer'
    cycle = directory / 'results' / 'unified-snapshot-runs' / generation
    messages = [dict(message_id=f'{role}_{market.upper()}', text=f'Synthetic {role}',
        NO_SEND=True, generation_id=generation) for role in ('MARKET', 'SUMMARY')]
    receipt = write_report_bundle(cycle / 'render' / 'investor-report', messages,
        report_context=dict(market=market, kind='regular', generation=generation, completed=SESSION))
    render = dict(run_id=generation, generation_id=generation, runtime_contract=INTEGRATED_CONTRACT,
        stage='RENDER', status='PASS', snapshot_sha256=digest('mock snapshot'),
        request_sha256=digest('mock request'), output=dict(messages=messages, investor_report=receipt))
    durable_json(cycle / 'render' / 'response.json', render)
    binding = dict(market=market, run_id=generation, include_summary=True, analysis_topology=INTEGRATED,
        source_generation=f'local-{market}-{SESSION}-source',
        message_ids=[row['message_id'] for row in messages])
    durable_json(cycle / 'intent.json', dict(child_binding=binding))
    terminal = dict(child_binding=binding, status=status, normal_messages_sent=False,
        failure_notifications_sent=False, messages=messages, messages_sha256=digest(messages),
        stage_receipts=[dict(stage=stage, status='PASS', response_sha256=digest(render) if stage == 'RENDER'
            else digest(stage)) for stage in research_stages(INTEGRATED)], investor_report=receipt)
    durable_json(cycle / 'terminal.json', terminal)
    if write_outer:
        durable_json(directory / 'intent.json', dict(basis=job.LOCAL_BASIS, market=market, session=SESSION,
            normal_messages_sent=False))
        durable_json(directory / 'terminal.json', terminal)
    return terminal, cycle


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('case', ['complete', 'partial', 'report_failure'])
def test_scheduler_journals_only_complete_after_terminal_commit(tmp_path, monkeypatch, market, case):
    settings_file, _ = configuration(tmp_path, market)
    code_pin(monkeypatch)
    status = PARTIAL if case == 'partial' else TERMINAL

    async def produce(_config, directory, session):
        assert session == SESSION
        assert not (directory / 'terminal.json').exists()
        terminal, cycle = completed_cycle(directory, market, status=status, write_outer=False)
        if case == 'report_failure':
            (cycle / 'render' / 'response.json').unlink()
        return terminal

    monkeypatch.setattr(job, '_local_registered_cycle', produce)
    now = datetime.fromisoformat('2026-12-11T16:00:00+09:00' if market == 'kr'
        else '2026-12-12T08:10:00+09:00')
    output = asyncio.run(job.run_local_scheduled(settings_file, market, now=now))
    directory = tmp_path / 'runs' / f'{market}-{SESSION}'
    assert output == json.loads((directory / 'terminal.json').read_bytes())
    results = list((directory / 'report-delivery').glob('*.result.json'))
    assert len(results) == (2 if case == 'complete' else 0)
    assert all(json.loads(path.read_bytes())['status'] == 'DRY_RUN_NOT_SENT' for path in results)
    failure = directory / 'report-delivery-failure.json'
    if case == 'report_failure':
        assert json.loads(failure.read_bytes())['status'] == 'REPORT_DELIVERY_FAILED_NO_AUTOMATIC_RETRY'
    else:
        assert not failure.exists()
    assert not (directory / 'STOP').exists()
    assert asyncio.run(job.run_local_scheduled(settings_file, market, now=now))['reason'] == 'SESSION_ALREADY_CONSUMED'


@pytest.mark.parametrize('tamper', ['outer_missing', 'qc', 'outer_messages', 'render', 'report_file'])
def test_noncanonical_terminal_or_report_cannot_enter_transport(tmp_path, tamper):
    directory = tmp_path / f'kr-{SESSION}'
    terminal, cycle = completed_cycle(directory, 'kr')
    if tamper == 'outer_missing':
        (directory / 'terminal.json').unlink()
    elif tamper == 'qc':
        terminal['status'] = 'QUALITY_RENDER_COMPLETE_NO_SEND'
        durable_json(directory / 'terminal.json', terminal)
        durable_json(cycle / 'terminal.json', terminal)
    elif tamper == 'outer_messages':
        terminal['messages'][0]['text'] = 'tampered'
        durable_json(directory / 'terminal.json', terminal)
    elif tamper == 'render':
        path = cycle / 'render' / 'response.json'
        render = json.loads(path.read_bytes())
        render['output']['messages'][0]['text'] = 'tampered'
        durable_json(path, render)
    else:
        (cycle / 'render' / 'investor-report' / terminal['investor_report']['files']['html']['path']).write_text('changed')
    calls = []
    notifier, _ = authorized_mock_notifier(lambda request: calls.append(request))
    with pytest.raises((FileNotFoundError, ValueError)):
        asyncio.run(job._deliver_completed_local_report(directory, market='kr', session=SESSION, notifier=notifier))
    assert not calls and not (directory / 'report-delivery').exists()


def test_existing_authority_only_and_mock_ids_are_separate_from_terminal(tmp_path):
    directory = tmp_path / f'us-{SESSION}'
    completed_cycle(directory, 'us')
    before = (directory / 'terminal.json').read_bytes()
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit('/', 1)[-1])
        assert (directory / 'terminal.json').read_bytes() == before
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 100 + len(calls)}})

    notifier, fingerprint = authorized_mock_notifier(handler)
    valid = notifier.settings
    for update in ({'notification_dry_run': True}, {'unified_snapshot_live_delivery_authorized': False},
            {'telegram_test_chat_id': valid.telegram_chat_id}):
        notifier.settings = valid.model_copy(update=update)
        with pytest.raises(ValueError, match='not_explicitly_authorized'):
            asyncio.run(job._deliver_completed_local_report(directory, market='us', session=SESSION, notifier=notifier))
    assert not calls and not (directory / 'report-delivery').exists()
    notifier.settings = valid
    with pytest.raises(ValueError, match='live_intent_or_destination_mismatch'):
        asyncio.run(job._deliver_completed_local_report(directory, market='us', session=SESSION, notifier=notifier))
    intent = directory / 'intent.json'
    durable_json(intent, dict(load_json(intent), report_delivery_mode='LIVE_REPORT_SEND',
                            report_destination_fingerprint=fingerprint))
    result = asyncio.run(job._deliver_completed_local_report(directory, market='us', session=SESSION, notifier=notifier))
    assert result == asyncio.run(job._deliver_completed_local_report(directory, market='us', session=SESSION, notifier=notifier))
    assert calls == ['sendMessage', 'sendDocument']
    assert [r['telegram_message_id'] for r in result['receipts']] == [101, 102]
    assert all(r['destination_fingerprint'] == fingerprint for r in result['receipts'])
    assert (directory / 'terminal.json').read_bytes() == before and not (directory / 'STOP').exists()
