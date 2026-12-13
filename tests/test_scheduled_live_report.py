"""Use actual scheduled delivery entrypoints with isolated outputs and mock Telegram."""

import asyncio
from datetime import datetime
import json
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.jobs import preopen_briefing as opening_job, unified_market_snapshot as regular_job
from app.services.investor_report import write_report_bundle
from app.services.notification_service import TelegramNotifier
from app.services.preopen_delivery import freeze_opening, render_preopen_messages
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.scheduled_report_delivery import scheduled_report_destination
from app.services.unified_run_artifacts import load_json
from tests.test_investor_report_delivery import no_network  # noqa: F401
from tests.test_local_launchd_entry import code_pin, configuration
from tests.test_regular_report_delivery import SESSION, completed_cycle


SEALED = dict(NOTIFICATION_DRY_RUN='false', UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED='true',
              NOTIFICATION_RECIPIENT_CLASS='production', NOTIFICATION_CHANNEL='telegram',
              TELEGRAM_BOT_TOKEN='synthetic-offline-token', TELEGRAM_CHAT_ID='712345678',
              TELEGRAM_TEST_CHAT_ID='-712345678', TELEGRAM_RETRY_ATTEMPTS='4')


def environment(path, **settings):
    path.write_text(''.join(f'{k}={v}\n' for k,v in (SEALED | settings).items()))


def configure(tmp_path, monkeypatch, market, mode='LIVE_REPORT_SEND', **settings):
    path, wire = configuration(tmp_path, market)
    env = Path(wire['settings_env_file'])
    for name in SEALED:
        monkeypatch.delenv(name, raising=False)
    environment(env, **settings)
    wire.update(mode=mode, analysis_topology='INTEGRATED_ANALYSIS_V1',
        execution_profile='SOL_62_HIGH_EXECUTION_V1', all_stage_timeout_retry=True,
        core_timeout_retry_mode='SPLIT_SINGLETON_V2', model_execution_policy='ALL_MODEL_STAGE_TWO_RETRY_V2')
    path.write_text(json.dumps(wire))
    code_pin(monkeypatch)
    monkeypatch.setattr(regular_job, '_local_monitoring_subjects', lambda _: ('SYNTHETIC',))
    return path, env


def use_mock(monkeypatch, handler):
    original = TelegramNotifier.__init__

    def attach(self):
        original(self, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(TelegramNotifier, '__init__', attach)


def regular_clock(monkeypatch, market):
    value = datetime.fromisoformat('2026-12-11T16:00:00+09:00' if market == 'kr'
        else '2026-12-12T08:10:00+09:00')

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return value.astimezone(tz)

    monkeypatch.setattr(regular_job, 'datetime', FixtureClock)


@pytest.mark.parametrize('change', [
    dict(NOTIFICATION_DRY_RUN='true'),
    dict(UNIFIED_SNAPSHOT_LIVE_DELIVERY_AUTHORIZED='false'),
    dict(NOTIFICATION_RECIPIENT_CLASS='test'),
    dict(TELEGRAM_TEST_CHAT_ID='0712345678'),
    dict(TELEGRAM_TEST_CHAT_ID=''),
])
def test_production_delivery_preflight_blocks_unapproved_before_analysis(tmp_path, monkeypatch, change):
    cfg, _ = configure(tmp_path, monkeypatch, 'kr', **change)
    regular_clock(monkeypatch, 'kr')
    monkeypatch.setattr(regular_job, '_local_registered_cycle', lambda *_: pytest.fail('analysis started'))
    use_mock(monkeypatch, lambda _: pytest.fail('Telegram attempted'))
    with pytest.raises(ValueError, match='not_explicitly_authorized|not_distinct'):
        asyncio.run(regular_job.run_local_scheduled(cfg, 'kr'))
    assert not list(tmp_path.rglob('intent.json'))


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('case', ['success', 'timeout', 'missing_id', 'partial_analysis', 'destination_drift'])
def test_regular_live_start_terminal_lease_and_no_resend(tmp_path, monkeypatch, market, case):
    cfg, env = configure(tmp_path, monkeypatch, market)
    regular_clock(monkeypatch, market)
    lease = regular_job.read_local_configuration(cfg, market).shared_lease_path
    calls = []
    directory = tmp_path / 'runs' / f'{market}-{SESSION}'

    async def produce(_config, root, session, *, registered_subjects):
        assert root == directory and session == SESSION and registered_subjects == ('SYNTHETIC',)
        terminal, _ = completed_cycle(root, market,
            status=PARTIAL if case == 'partial_analysis' else TERMINAL, write_outer=False)
        if case == 'destination_drift':
            environment(env, TELEGRAM_CHAT_ID='712345679')
        return terminal

    def send(request):
        method = request.url.path.rsplit('/', 1)[-1]
        calls.append(method)
        with regular_job._local_lock(lease, existing=True):
            assert load_json(directory / 'terminal.json')['normal_messages_sent'] is False
        assert len(list((directory / 'report-delivery').glob('*.intent.json'))) == len(calls)
        if method == 'sendDocument':
            if case == 'timeout':
                raise httpx.ReadTimeout('uncertain', request=request)
            if case == 'missing_id':
                return httpx.Response(200, json={'ok': True, 'result': {}})
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 100 + len(calls)}})

    use_mock(monkeypatch, send)
    monkeypatch.setattr(regular_job, '_local_registered_cycle', produce)
    result = asyncio.run(regular_job.run_local_scheduled(cfg, market))
    again = asyncio.run(regular_job.run_local_scheduled(cfg, market))
    rows = [load_json(path) for path in (directory / 'report-delivery').glob('*.result.json')]
    assert again['reason'] == 'SESSION_ALREADY_CONSUMED'
    assert load_json(directory / 'terminal.json')['status'] == result['status']
    assert not (directory / 'STOP').exists()
    if case == 'success':
        assert result['report_delivery']['status'] == 'COMPLETE'
        assert sorted(row['telegram_message_id'] for row in rows) == [101, 102]
    elif case in {'timeout', 'missing_id'}:
        assert result['report_delivery']['normal_messages_sent'] is None
        assert [row['telegram_message_id'] for row in rows] == [101]
    else:
        assert result['report_delivery']['status'] != 'COMPLETE' and not rows
    assert calls == ([] if case in {'partial_analysis', 'destination_drift'} else ['sendMessage', 'sendDocument'])


def test_injected_historical_clock_and_one_shot_are_no_go(tmp_path, monkeypatch):
    cfg, _ = configure(tmp_path, monkeypatch, 'us')
    for override in (dict(now=datetime.fromisoformat('2026-12-12T08:10:00+09:00')),
                     dict(one_shot_tag='us-existing-once')):
        with pytest.raises(ValueError, match='requires_natural_integrated_schedule'):
            asyncio.run(regular_job.run_local_scheduled(cfg, 'us', **override))
    assert not (tmp_path / 'runs').exists()


def test_scheduled_live_rejects_extra_text_parts_before_first_intent(tmp_path, monkeypatch):
    from app.services import investor_report_brief

    cfg, _ = configure(tmp_path, monkeypatch, 'kr')
    regular_clock(monkeypatch, 'kr')
    monkeypatch.setattr(investor_report_brief, 'render_telegram_brief', lambda _: 'Long briefing\n' * 800)

    async def produce(_config, root, session, **_):
        return completed_cycle(root, 'kr', write_outer=False)[0]

    monkeypatch.setattr(regular_job, '_local_registered_cycle', produce)
    use_mock(monkeypatch, lambda _: pytest.fail('Extra part must be rejected before first dispatch'))
    result = asyncio.run(regular_job.run_local_scheduled(cfg, 'kr'))
    assert result['status'] == TERMINAL
    assert result['report_delivery']['status'] == 'REPORT_DELIVERY_FAILED_NO_AUTOMATIC_RETRY'
    assert not list(tmp_path.rglob('*.intent.json'))


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('case', ['success', 'partial', 'late', 'offline', 'wrong_destination'])
def test_preopen_freeze_then_delivery_and_no_catch_up(tmp_path, monkeypatch, market, case):
    config_file, env = configure(tmp_path, monkeypatch, market)
    config = regular_job.read_local_configuration(config_file, market)
    _, fingerprint = scheduled_report_destination(config)
    root = tmp_path / 'openings-root'
    roots = {market: Path(config.run_root)}
    now = [datetime.fromisoformat(f'2026-12-11T{"07:30" if market == "kr" else "22:30"}:00+09:00')]
    calls = []
    prepared = []

    def clock():
        return now[0]

    monkeypatch.setattr(opening_job, 'utc_now', clock)
    monkeypatch.setattr(opening_job, '_verify_local_code_pin', lambda _: 'a' * 40)

    async def prepare(opening, name, window, _roots, scope, **options):
        assert name == market and options['settings'].notification_dry_run
        prepared.append(opening)
        messages = render_preopen_messages([dict(message_id=f'MARKET_{market.upper()}', text='Opening', NO_SEND=True)])
        bundle = opening / 'investor-report'
        report = write_report_bundle(bundle, messages, report_context=dict(kind='preopen', market=market,
            opening_session=str(window.opening_session), completed=str(window.base_session), generation='prior'))
        result = await freeze_opening(opening=opening, **scope, messages=messages, metadata=dict(
            investor_report=report, investor_report_directory=bundle.relative_to(root).as_posix()))
        if case == 'late':
            now[0] = window.delivery_end
        return result

    def send(request):
        assert (prepared[0] / 'completed.json').is_file()
        calls.append(request.url.path.rsplit('/', 1)[-1])
        if case == 'partial' and calls[-1] == 'sendDocument':
            return httpx.Response(200, json={'ok': True, 'result': {}})
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 20 + len(calls)}})

    monkeypatch.setattr(opening_job, '_prepare_opening', prepare)
    use_mock(monkeypatch, send)
    opts = dict(run_roots=roots, preview_root=root, clock=clock, collect=True,
        shared_lease_path=config.shared_lease_path, settings=Settings(_env_file=env),
        configuration=config, recipient_fingerprint=fingerprint)
    if case == 'offline':
        with pytest.raises(ValueError, match='requires_natural_configured_opening'):
            asyncio.run(opening_job.run_preopen(market, **(opts | {'clock': lambda: now[0], 'collect': False})))
        assert not prepared and not calls
        return
    if case == 'wrong_destination':
        with pytest.raises(ValueError, match='preopen_live_freeze_destination_mismatch'):
            asyncio.run(opening_job.run_preopen(market, **(opts | {'recipient_fingerprint': 'f' * 64})))
        assert not prepared and not calls and not list(root.rglob('completed.json'))
        return
    baseline = now[0]
    result = asyncio.run(opening_job.run_preopen(market, **opts))
    now[0] = baseline
    repeat = asyncio.run(opening_job.run_preopen(market, **opts))
    assert repeat['duplicate'] and not repeat['normal_messages_sent'] and 'report_delivery' not in repeat
    assert len(prepared) == 1 and not result['normal_messages_sent']
    assert result['report_delivery']['status'] == dict(
        success='COMPLETE', partial='PARTIAL', late='OPENING_DELIVERY_WINDOW_CLOSED')[case]
    assert calls == ([] if case == 'late' else ['sendMessage', 'sendDocument'])
