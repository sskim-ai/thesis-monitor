"""Presentation delivery boundaries use mock transports only; no external send."""
import asyncio
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import socket

import httpx
import pytest

from app.services.investor_report import write_report_bundle
from app.services.preopen_delivery import deliver_preopen, render_preopen_messages
from app.services.production_delivery import ProductionDelivery, report_delivery_plan
from app.services.unified_snapshot_contract import digest
from tests.test_preopen_delivery import mock_notifier


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*_args, **_kwargs):
        raise AssertionError('report delivery tests allow only the in-memory mock transport')
    monkeypatch.setattr(socket.socket, 'connect', denied)


def bundle(root, *, messages=None):
    messages = messages or [dict(message_id='MARKET_KR', text='보존된 시장 원문', NO_SEND=True)]
    receipt = write_report_bundle(root, messages, report_context=dict(market='kr', kind='regular',
        completed='2026-12-11', generation='accepted-run'))
    return messages, receipt


def send_report(delivery, root, messages, receipt):
    return asyncio.run(delivery.deliver_report(run_id='same-run', generation_id='same-generation',
        bundle_root=root, receipt=receipt, canonical_messages=messages))


def test_no_send_journals_every_long_brief_part_and_document_without_a_notifier(monkeypatch, tmp_path):
    from app.services import investor_report_brief
    monkeypatch.setattr(investor_report_brief, 'render_telegram_brief', lambda _: '분석 🧪\n' * 1900)
    root = tmp_path / 'report'
    messages, receipt = bundle(root)
    before = deepcopy(messages)
    delivery = ProductionDelivery(root=tmp_path / 'ledger', fingerprint=digest('local'),
        dry_run=True, live_authorized=False, notifier=None)
    first = send_report(delivery, root, messages, receipt)
    assert first == send_report(delivery, root, messages, receipt)
    plan = report_delivery_plan(bundle_root=root, receipt=receipt,
        canonical_messages=messages, generation_id='same-generation')
    assert first['presentation_count'] == 2 and first['physical_count'] == len(plan) > 2
    assert [r['message_id'] for r in first['receipts']] == [r['message_id'] for r in plan]
    assert all(len(r['text'].encode('utf-16-le')) // 2 <= 4096 for r in plan[:-1])
    assert plan[-1]['kind'] == 'document' and first['normal_messages_sent'] is False
    assert messages == before


def test_mock_delivery_uses_one_text_and_exact_html_then_suppresses_successes(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': len(calls)}})
    notifier, fingerprint = mock_notifier(handler)
    root = tmp_path / 'report'
    messages, receipt = bundle(root)
    before = deepcopy(messages)
    delivery = ProductionDelivery(root=tmp_path / 'ledger', fingerprint=fingerprint,
        dry_run=False, live_authorized=True, notifier=notifier)
    first = send_report(delivery, root, messages, receipt)
    assert first == send_report(delivery, root, messages, receipt)
    assert [r.url.path.rsplit('/', 1)[-1] for r in calls] == ['sendMessage', 'sendDocument']
    assert (root / receipt['files']['html']['path']).read_bytes() in calls[-1].content
    assert b'Content-Type: text/html' in calls[-1].content
    assert first['receipts'][1]['content_sha256'] == receipt['files']['html']['sha256']
    assert notifier.settings.telegram_retry_attempts == 4 and messages == before


@pytest.mark.parametrize('fail_part', ['sendMessage', 'sendDocument'])
def test_ambiguous_mock_attempt_is_single_and_is_never_repeated(tmp_path, fail_part):
    calls = []
    def handler(request):
        name = request.url.path.rsplit('/', 1)[-1]
        calls.append(name)
        if name == fail_part:
            return httpx.Response(503, json={'ok': False})
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': len(calls)}})
    notifier, fingerprint = mock_notifier(handler)
    root = tmp_path / 'report'
    messages, receipt = bundle(root)
    delivery = ProductionDelivery(root=tmp_path / 'ledger', fingerprint=fingerprint,
        dry_run=False, live_authorized=True, notifier=notifier)
    with pytest.raises(RuntimeError):
        send_report(delivery, root, messages, receipt)
    initial_calls = list(calls)
    with pytest.raises(RuntimeError, match='uncertain'):
        send_report(delivery, root, messages, receipt)
    assert calls == initial_calls and calls.count(fail_part) == 1


def test_file_change_is_rejected_before_any_mock_dispatch(tmp_path):
    calls = []
    notifier, fingerprint = mock_notifier(lambda request: calls.append(request))
    root = tmp_path / 'report'
    messages, receipt = bundle(root)
    (root / receipt['files']['html']['path']).write_text('changed')
    delivery = ProductionDelivery(root=tmp_path / 'ledger', fingerprint=fingerprint,
        dry_run=False, live_authorized=True, notifier=notifier)
    with pytest.raises(ValueError, match='file_changed'):
        send_report(delivery, root, messages, receipt)
    assert calls == [] and not (tmp_path / 'ledger').exists()


def test_preopen_report_partial_readback_keeps_canonical_census_and_uncertain_document(tmp_path):
    calls = []
    def handler(request):
        name = request.url.path.rsplit('/', 1)[-1]
        calls.append(name)
        if name == 'sendDocument':
            return httpx.Response(200, json={'ok': True, 'result': {}})
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 1}})
    notifier, fingerprint = mock_notifier(handler)
    day = date(2026, 12, 14)
    report_root = tmp_path / 'openings' / 'kr' / day.isoformat() / 'investor-report'
    messages = render_preopen_messages([dict(message_id=key, text=key + ' 원문', NO_SEND=True)
        for key in ('MARKET_KR', 'SUMMARY_KR', 'ALPHA')])
    _, receipt = bundle(report_root, messages=messages)
    metadata = dict(investor_report=receipt,
        investor_report_directory=report_root.relative_to(tmp_path).as_posix())
    kwargs = dict(root=tmp_path, market='kr', opening_session=day, recipient_fingerprint=fingerprint,
        messages=messages, dry_run=False, live_authorized=True, notifier=notifier, metadata=metadata)
    first = asyncio.run(deliver_preopen(**kwargs))
    second = asyncio.run(deliver_preopen(**kwargs))
    assert first['status'] == second['status'] == 'PARTIAL'
    assert first['logical_count'] == 3 and first['physical_count'] == first['presentation_count'] == 2
    assert first['completed_parts'] == 1 and first['uncertain_parts'] == 1
    assert second['duplicate'] and calls == ['sendMessage', 'sendDocument']
    manifest = json.loads(Path(first['manifest_path']).read_bytes())
    assert manifest['messages'] == messages and len(manifest['report_delivery_items']) == 2
