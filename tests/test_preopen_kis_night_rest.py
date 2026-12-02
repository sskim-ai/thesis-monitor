"""Opening entry point with a synthetic REST wire and raw receipt replay."""

import asyncio
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.jobs.probe_krx_night_futures import KRX_FUTURES_DAILY_URL
from app.services.kis_night_collection import KIS_MASTER_URL
from app.services.preopen_briefing import preopen_window, render_briefing
from app.services.preopen_delivery import render_preopen_messages
from app.services.preopen_sources import collect_preopen_sources
from app.services.unified_snapshot_contract import digest
from tests.test_kis_night_collection import PRODUCT_CODES, PRODUCT_ISINS, TOKEN, master, sample


AT = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
KOSPI = 'KRX_KOSPI200_NIGHT_FUT'
KOSDAQ = 'KRX_KOSDAQ150_NIGHT_FUT'


class OpeningWire:
    def __init__(self, *, at=AT, fail_product=None, krx_same_contract_paired=None):
        self.at = at
        self.calls = []
        self.fail_product = fail_product
        self.krx_same_contract_paired = krx_same_contract_paired

    def clock(self):
        return self.at

    def respond(self, request):
        self.at += timedelta(seconds=2)
        if str(request.url) == KIS_MASTER_URL:
            self.calls.append('master')
            return httpx.Response(200, content=master())
        if request.method == 'POST':
            self.calls.append('auth')
            return httpx.Response(200, content=TOKEN)
        if str(request.url).startswith(KRX_FUTURES_DAILY_URL):
            day = request.url.params['basDd']
            self.calls.append('krx:' + day)
            session = '정규' if day == '20261201' else '야간'
            rows = [self.krx_row('KOSDAQ150', '코스닥150', session, day, '1230.00', '1243.00')]
            if self.krx_same_contract_paired is not None:
                rows.append(self.krx_row('KOSPI200', '코스피200', session, day,
                    '800.00', '840.10' if self.krx_same_contract_paired == 'conflict' else '840.05'))
            return httpx.Response(200, json={'OutBlock_1': rows})
        product = next(p for p in PRODUCT_CODES if PRODUCT_CODES[p] == request.url.params['FID_INPUT_ISCD'])
        period = 'DAY' if request.url.params['FID_COND_MRKT_DIV_CODE'] == 'F' else request.url.params['FID_PERIOD_DIV_CODE']
        self.calls.append(product + ':' + period)
        if self.fail_product == product and period == 'D':
            return httpx.Response(200, json={'rt_cd': '1', 'msg_cd': 'MOCK'})
        return httpx.Response(200, content=sample(product))

    @staticmethod
    def krx_row(product, base, session, day, regular, night):
        close = regular if session == '정규' else night
        return dict(BAS_DD=day, ISU_CD=PRODUCT_ISINS[product], ISU_NM=f'{base} F 202612',
            PROD_NM=base + '선물', MKT_NM=session, TDD_CLSPRC=close, TDD_OPNPRC=close,
            TDD_HGPRC=close, TDD_LWPRC=close, ACC_TRDVOL='100')


def run(root, wire, *, market='kr', network=True, destination=True):
    settings = Settings(_env_file=None, kis_kr_night_rest_enabled=True, ohlcv_base_url='',
        kis_app_key='synthetic-application-key', kis_app_secret='synthetic-secret-binding',
        krx_open_api_key='synthetic-krx-key')
    return asyncio.run(collect_preopen_sources(market, opening_session=wire.at.date(), rows=(),
        cutoff=wire.at + timedelta(minutes=15), run_roots={'kr': root / 'regular'},
        settings=settings, enable_network=network, clock=wire.clock,
        transport=httpx.MockTransport(wire.respond),
        capture_directory=root / wire.at.strftime('%H%M') / 'source' if destination else None))


def test_kr_opening_rest_wire_flows_to_message_with_custody_and_later_read_only_reuse(tmp_path):
    wire = OpeningWire()
    output = run(tmp_path, wire)
    assert output['requests'] == {'kis_night_rest': 10}
    assert output['night_futures']['maximum_physical_http'] == 10
    assert output['night_futures']['krx_fallback_maximum_http'] == 0
    assert output['night_futures']['combined_maximum_physical_http'] == 12
    assert len(wire.calls) == 10 and not any(call.startswith('krx:') for call in wire.calls)
    assert [row['series'] for row in output['market']] == [KOSPI, KOSDAQ]
    first, second = output['market']
    assert all(row['change_pct'] is None and row['evidence_class'] == 'SYNTHETIC' for row in (first, second))
    assert first['provider_raw_date'] == '20261201' and first['night_end_date'] == '2026-12-02'
    assert second['period_statuses'] == {'W': 'IN_PROGRESS', 'M': 'IN_PROGRESS'}
    custody = output['night_futures']['custody']
    assert custody['original_count'] == 9
    originals = tmp_path / '0730' / custody['root']
    audit = json.loads((originals / 'admission.json').read_bytes())
    assert custody['sha256'] == digest(audit)
    assert len(audit['attempts']) == 10 and not any(
        b'synthetic-memory-only-bearer' in p.read_bytes() for p in originals.rglob('*') if p.is_file())

    at = wire.at
    window = preopen_window('kr', at)
    regular = dict(message_id='MARKET_KR', text='원래 시장 출력')
    base = SimpleNamespace(status='COMPLETE', cutoff=None, session=window.base_session,
        messages=[regular], rows=[], is_current=True)
    rendered = render_preopen_messages(render_briefing('kr', window, base, output, at))
    market, summary = rendered
    assert '합성 · 코스피200 야간선물 종가 840.05pt' in market['text']
    assert '12/01 18:00~12/02 06:00 KST 완료' in market['text']
    assert '같은 계약 주간 종가 미확인으로 대비 미산출' in market['text']
    assert '주봉 진행 중 / 월봉 진행 중' in market['text']
    assert '장전 현재 선물 미확보' in market['text']
    assert market['text'].endswith(regular['text']) and market['base_content_sha256'] == digest(regular['text'])
    assert '한국 완료 야간선물' in summary['text']

    us_wire = OpeningWire(at=datetime.fromisoformat('2026-12-02T22:30:00+09:00'))
    replay = run(tmp_path, us_wire, market='us')
    assert replay['requests'] == {} and us_wire.calls == []
    assert replay['night_futures']['maximum_physical_http'] == 0
    assert [row['observation_origin'] for row in replay['market']] == ['REUSED_ORIGINAL', 'REUSED_ORIGINAL']
    assert [row['observation_timestamp'] for row in replay['market']] == [
        row['observation_timestamp'] for row in output['market']]


@pytest.mark.parametrize('paired', [None, 'conflict', 'agrees'])
def test_failed_one_product_runs_one_exact_krx_pair_and_keeps_independent_result(tmp_path, paired):
    wire = OpeningWire(fail_product='KOSDAQ150', krx_same_contract_paired=paired)
    output = run(tmp_path, wire)
    assert wire.calls.count('krx:20261201') == wire.calls.count('krx:20261202') == 1
    assert output['requests']['krx_night_futures'] == 2
    assert output['night_futures']['krx_fallback_maximum_http'] == 2
    assert output['night_futures']['coverage']['KOSDAQ150:D'] != 'CAPTURED'
    rows = {row['series']: row for row in output['market']}
    assert rows[KOSDAQ]['provider'] == 'krx_night_futures'
    assert rows[KOSDAQ]['comparison_reference_price'] == 1230.0
    assert rows[KOSDAQ]['source_ref'].startswith('source/receipt-')
    assert set(output['night_futures']['krx_cache_reuse'].values()) == {'REUSABLE_ORIGINAL'}
    assert (KOSPI not in rows) is (paired == 'conflict')
    assert any(c.get('reason') == 'SAME_CONTRACT_SOURCE_CONFLICT' for c in output['coverage']) is (paired == 'conflict')
    if paired == 'agrees':
        assert rows[KOSPI]['provider'] == 'kis' and rows[KOSPI]['comparison_reference_price'] == 800.0
        assert rows[KOSPI]['change_pct'] == pytest.approx((840.05 / 800.0 - 1) * 100)
        later = OpeningWire(at=datetime.fromisoformat('2026-12-02T22:30:00+09:00'))
        reread = run(tmp_path, later, market='us')
        assert later.calls == [] and reread['requests'] == {}
        assert {row['series']: row['observation_origin'] for row in reread['market']} == {
            KOSPI: 'REUSED_ORIGINAL', KOSDAQ: 'REUSED_ORIGINAL'}
        assert reread['market'][0]['comparison_reference_price'] == 800.0


def test_late_original_is_not_retroactive_even_in_the_same_completed_session(tmp_path):
    late_wire = OpeningWire(at=datetime.fromisoformat('2026-12-02T08:52:00+09:00'))
    assert len(run(tmp_path, late_wire)['market']) == 2
    for early in (AT, datetime.fromisoformat('2026-12-02T08:10:00+09:00')):
        early_wire = OpeningWire(at=early)
        result = run(tmp_path, early_wire, network=False, destination=False)
        assert not result['market'] and not early_wire.calls
        assert result['night_futures']['physical_http'] == 0
