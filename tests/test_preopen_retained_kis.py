"""Contract-shaped synthetic WS frames. The actual production capture is separate."""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.jobs import preopen_briefing as job
from app.services import preopen_briefing as briefing
from app.services.preopen_retained_kis import CONTRACT, SYNTHETIC, RetainedKisOpening, attach_retained_kis_opening
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded


AT = datetime.fromisoformat('2026-12-01T08:31:00-05:00')
WINDOW = briefing.preopen_window('us', AT)
STOCK = {'ticker': 'EXAMPLE', 'preopen': {
    'security': dict(canonical_security_id='issuer-class-a', exchange='NASDAQ', share_class='Class A', country='US'),
    'security_id': 'issuer-class-a', 'market': 'us', 'currency': 'USD', 'price_basis': 'unadjusted_close',
    'close': 100, 'current_scenario': {'stop_ref': 'accepted', 'stop': 95}},
    'status': 'COMPLETE', 'economic': 'ATTRACTIVE'}


def artifact(directory, prefix, content, extension):
    pin = sha256_bytes(content)
    (directory / f'{prefix}-{pin}.{extension}').write_bytes(content)
    return pin


def example(directory, *, future=False, map_edit=None, receipt_edit=None, field_edit=None, ack_edit=None):
    tr_id = 'HDFFF020' if future else 'HDFSCNT0'
    tr_key = '1ESZ26' if future else 'DNASEXAMPLE'
    master = (tr_key.encode().ljust(107) + b'CME'.ljust(28) + b'2'.ljust(5) + b' ' * 58 + b'\n'
              if future else b'synthetic stock master proof')
    mapping = dict(tr_id=tr_id, tr_key=tr_key, currency='USD',
        original_master_sha256=artifact(directory, 'ws-master', master, 'bin'),
        protocol_proof_sha256=artifact(directory, 'ws-protocol', b'synthetic protocol proof', 'bin'))
    if future:
        mapping.update(exchange='CME', contract_code='ESZ26', expiration='2026-12-18', roll_date='2026-12-14',
            trade_clock='TRADE_RECV_DATE_TIME_KST', session_clock='CME_LOCAL', active_trade_code='T',
            price_scale=2, price_encoding='SCALED_INTEGER', price_unit='INDEX_POINTS')
        fields = [tr_key, '20261201', '20261130', '170000', '20261201', '160000', '999999',
                  '20261201', '223058', 'T', '555125', '1'] + ['0'] * 13
    else:
        mapping.update(exchange='NASDAQ', ticker='EXAMPLE', security_id='issuer-class-a',
                       share_class='Class A', pre_market_code='P')
        fields = [tr_key, 'EXAMPLE', '2', '20261201', '20261201', '083058', '20261201', '223058',
                  '0', '0', '0', '90', '0', '0', '0', '0', '0', '0', '0', '1', '0', '0', '0', '0', '0', 'P']
    if field_edit:
        fields[field_edit[0]] = field_edit[1]
    mapping.update(map_edit or {})
    acknowledgement = dict(header=dict(tr_id=tr_id, tr_key=tr_key), body=dict(rt_cd='0', msg1='SUBSCRIBE SUCCESS'))
    acknowledgement.update(ack_edit or {})
    raw = f"0|{tr_id}|001|{'^'.join(fields)}".encode()
    receipt = dict(
        contract=CONTRACT, provider='kis', transport='WEBSOCKET', body_status='RETAINED', tr_id=tr_id, tr_key=tr_key,
        evidence_class=SYNTHETIC,
        requested_at=(AT - timedelta(seconds=20)).isoformat(), ack_received_at=(AT - timedelta(seconds=10)).isoformat(),
        received_at=(AT - timedelta(seconds=1)).isoformat(), raw_bytes=len(raw),
        mapping_sha256=artifact(directory, 'ws-mapping', encoded(mapping), 'json'),
        ack_sha256=artifact(directory, 'ws-ack', encoded(acknowledgement), 'json'),
        raw_sha256=artifact(directory, 'body', raw, 'bin'))
    receipt.update(receipt_edit or {})
    pin = digest(receipt)
    (directory / f'receipt-{pin}.json').write_bytes(encoded(receipt))
    return pin, receipt


def attach(directory, output, *pins, cutoff=AT):
    sources = dict(market=[], events={}, coverage=[dict(topic='market', provider='futures', status='UNAVAILABLE')])
    attach_retained_kis_opening(sources, (STOCK,), RetainedKisOpening(directory, pins), output,
        session=WINDOW.opening_session, start=WINDOW.collection_start, cutoff=cutoff)
    return sources


def base_fixture():
    return SimpleNamespace(status='COMPLETE', session=date(2026, 11, 30), cutoff=None, is_current=True,
        rows=(STOCK,), messages=(dict(message_id='MARKET_US', text='기존 시장'),
            dict(message_id='SUMMARY_US', text='기존 요약', summary_binding=dict(rows=[STOCK])),
            dict(message_id='EXAMPLE', text='보존된 상세')))


def test_raw_stock_and_fixed_contract_frame_render_levels_only(tmp_path):
    stock, s_receipt = example(tmp_path)
    future, _ = example(tmp_path, future=True)
    output = tmp_path / 'output'
    sources = attach(tmp_path, output, stock, future)
    assert (output / f"body-{s_receipt['raw_sha256']}.bin").read_bytes() == (
        tmp_path / f"body-{s_receipt['raw_sha256']}.bin").read_bytes()
    market, summary, detail = briefing.render_briefing('us', WINDOW, base_fixture(), sources, AT)
    assert '합성 · ESZ26 5551.25 pt' in market['text'] and '동일계약 비교 미확보' in market['text']
    assert '장전 현재 선물 미확보' in market['text']
    assert '+999999' not in market['text'] and '실제 가격 미확보' in market['text']
    assert '장전 합성 시세 재생 1종목 · 종가 비교 0종목' in summary['text']
    assert '장전 90 USD' in detail['text'] and '무효화선 이하' not in detail['text']
    assert detail['base_content_sha256'] == digest('보존된 상세')
    assert all('http_status' not in row and row['transport'] == 'WEBSOCKET'
               for row in sources['coverage'] if row['status'] == 'OBSERVED')


@pytest.mark.parametrize('mutations,reason', [
    ({'field_edit': (1, 'WRONG')}, 'STOCK_IDENTITY_OR_SESSION_MISMATCH'),
    ({'map_edit': {'share_class': 'Class C'}}, 'STOCK_IDENTITY_OR_SESSION_MISMATCH'),
    ({'field_edit': (25, 'OTHER')}, 'STOCK_IDENTITY_OR_SESSION_MISMATCH'),
    ({'field_edit': (7, '223057')}, 'STOCK_TRADE_CLOCK_MISMATCH'),
    ({'receipt_edit': {'received_at': '2026-12-01T08:31:07-05:00'}}, 'CAPTURE_OUTSIDE_OPENING'),
    ({'ack_edit': {'body': {'rt_cd': '1', 'msg1': 'SUBSCRIBE ERROR'}}}, 'SUBSCRIPTION_NOT_CONFIRMED'),
    ({'future': True, 'map_edit': {'roll_date': '2026-12-01'}}, 'FUTURES_CONTRACT_OR_SCALE_MISMATCH'),
    ({'future': True, 'map_edit': {'trade_clock': 'LOCAL_RECEIPT'}}, 'FUTURES_CONTRACT_OR_SCALE_MISMATCH'),
    ({'future': True, 'field_edit': (5, '073000')}, 'FUTURES_TRADE_OUTSIDE_CONTRACT_SESSION'),
    ({'future': True, 'field_edit': (10, '5551.25')}, 'FUTURES_PRICE_ENCODING_MISMATCH'),
    ({'future': True, 'map_edit': {'price_scale': 3}}, 'FUTURES_MASTER_MISMATCH'),
])
def test_wrong_identity_session_transport_or_scale_withholds_only_the_price(tmp_path, mutations, reason):
    pin, _ = example(tmp_path, **mutations)
    sources = attach(tmp_path, tmp_path / 'output', pin)
    assert sources['coverage'][-1]['reason'] == reason
    assert briefing.render_briefing('us', WINDOW, base_fixture(), sources, AT)[2]['text'].endswith('보존된 상세')
    assert not sources.get('quotes') and not sources['market']


def test_hash_mismatch_and_stale_retained_frames_are_unavailable(tmp_path):
    pin, receipt = example(tmp_path)
    output = tmp_path / 'output'
    stale = attach(tmp_path, output, pin, cutoff=AT + timedelta(seconds=61))
    assert stale['coverage'][-1]['reason'] == 'TRADE_OUTSIDE_OPENING_OR_STALE'
    body = tmp_path / f"body-{receipt['raw_sha256']}.bin"
    body.write_bytes(body.read_bytes().replace(b'^90^', b'^91^'))
    assert attach(tmp_path, output, pin)['coverage'][-1]['reason'] == 'CAPTURE_BYTES_MISMATCH'
    assert not output.exists()


def test_cannot_render_an_original_when_retention_fails(tmp_path):
    pin, _ = example(tmp_path)
    output = tmp_path / 'file_in_place_of_directory'
    output.write_bytes(b'blocked')
    sources = attach(tmp_path, output, pin)
    assert sources['coverage'][-1]['reason'] == 'RETAINED_TRADE_WRITE_FAILED'
    assert not sources.get('source_receipts') and not sources.get('quotes')


def test_opening_job_connects_offline_pinned_receipts_to_frozen_output(tmp_path, monkeypatch):
    pin, _ = example(tmp_path)
    base = base_fixture()
    base.query_rows = lambda: (STOCK,)
    base.terminal = {}
    base.omitted = {}
    base.generation_id = base.source_generation_id = base.code_commit = base.completed_at = None
    base.subjects, base.messages_sha256 = ('EXAMPLE',), digest(base.messages)
    monkeypatch.setattr(job, 'read_preopen_base', lambda *_, **_kwargs: base)

    async def offline(market, **kwargs):
        assert market == 'us' and kwargs['enable_network'] is False
        return dict(market=[], events={}, coverage=[])

    monkeypatch.setattr(job, 'collect_preopen_sources', offline)
    result = asyncio.run(job.run_preopen('us', run_roots={'us': tmp_path}, preview_root=tmp_path / 'preview',
        clock=lambda: AT, retained_kis_opening=RetainedKisOpening(tmp_path, (pin,))))
    assert result['normal_messages_sent'] is False
    assert tuple((tmp_path / 'preview').rglob(f'receipt-{pin}.json'))
