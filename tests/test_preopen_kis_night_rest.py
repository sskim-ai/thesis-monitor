"""Opening entry point with a synthetic REST wire and raw receipt replay."""

import asyncio
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.services.kis_night_collection import KIS_MASTER_URL, NOT_DISPATCHED_PROVIDER_STOP, replay_kis_night_admissions
from app.services.preopen_briefing import _completed_night_market_line, preopen_window, render_briefing
from app.services.preopen_delivery import render_preopen_messages
from app.services.preopen_sources import collect_preopen_sources
from app.services.unified_snapshot_contract import digest
from tests.test_kis_night_collection import FULL_SLOTS, PRODUCT_CODES, TOKEN, master, sample


AT = datetime.fromisoformat('2026-12-02T07:30:00+09:00')
KOSPI = 'KRX_KOSPI200_NIGHT_FUT'
KOSDAQ = 'KRX_KOSDAQ150_NIGHT_FUT'
PRIOR_CLOSE = {'KOSPI200': '813.90', 'KOSDAQ150': '1266.00'}


@pytest.fixture(autouse=True)
def test_volume(monkeypatch):
    monkeypatch.setattr('app.services.research_artifact_budget.os.statvfs',
                        lambda _: SimpleNamespace(f_bavail=20 * 1024**3, f_frsize=1))


class OpeningWire:
    def __init__(self, *, at=AT, failed_slots=(), prior_close=True):
        self.at = at
        self.calls = []
        self.failed_slots = set(failed_slots)
        self.prior_close = prior_close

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
        assert request.url.params['FID_COND_MRKT_DIV_CODE'] == 'CM'
        product = next(p for p in PRODUCT_CODES if PRODUCT_CODES[p] == request.url.params['FID_INPUT_ISCD'])
        period = request.url.params['FID_PERIOD_DIV_CODE']
        slot = product + ':' + period
        self.calls.append(slot)
        if slot in self.failed_slots:
            return httpx.Response(200, json={'rt_cd': '1', 'msg_cd': 'MOCK'})
        payload = json.loads(sample(product))
        if self.prior_close and period == 'D':
            previous = json.loads(sample(product, day='20261130', close=PRIOR_CLOSE[product]))
            payload['output2'] += previous['output2']
        if product == 'KOSDAQ150' and period == 'D':
            for row in payload['output2']:
                row['futs_bsop_date'] = row.pop('stck_bsop_date')
        return httpx.Response(200, json=payload)


def run(root, wire, *, market='kr', network=True, destination=True, enabled=True):
    settings = Settings(_env_file=None, kis_kr_night_rest_enabled=enabled, ohlcv_base_url='',
        kis_app_key='synthetic-application-key', kis_app_secret='synthetic-secret-binding',
        krx_open_api_key='placeholder-value-8')
    return asyncio.run(collect_preopen_sources(market, opening_session=wire.at.date(), rows=(),
        cutoff=wire.at + timedelta(minutes=15), run_roots={'kr': root / 'regular'},
        settings=settings, enable_network=network, clock=wire.clock,
        transport=httpx.MockTransport(wire.respond),
        capture_directory=root / wire.at.strftime('%H%M') / 'source' if destination else None))


def render(output, at):
    window = preopen_window('kr', at)
    regular = dict(message_id='MARKET_KR', text='원래 시장 출력')
    base = SimpleNamespace(status='COMPLETE', cutoff=None, session=window.base_session,
        messages=[regular], rows=[], is_current=True)
    market, summary = render_preopen_messages(render_briefing('kr', window, base, output, at))
    assert market['text'].endswith(regular['text']) and market['base_content_sha256'] == digest(regular['text'])
    return market['text'], summary['text']


def test_kr_opening_rest_wire_flows_to_message_with_custody_and_later_read_only_reuse(tmp_path):
    wire = OpeningWire()
    output = run(tmp_path, wire)
    assert output['requests'] == {'kis_night_rest': 8}
    assert output['night_futures']['maximum_physical_http'] == 8
    assert not any(key.startswith('krx_') for key in output['night_futures'])
    assert wire.calls == ['master', 'auth', 'KOSPI200:D', 'KOSDAQ150:D',
                          'KOSPI200:W', 'KOSDAQ150:W', 'KOSPI200:M', 'KOSDAQ150:M']
    assert [row['series'] for row in output['market']] == [KOSPI, KOSDAQ]
    first, second = output['market']
    assert all(row['comparison_reference_session'] == 'NIGHT' and row['evidence_class'] == 'SYNTHETIC'
               for row in (first, second))
    assert first['change_pct'] == pytest.approx((840.05 / 813.90 - 1) * 100)
    assert second['change_pct'] == pytest.approx((1243.0 / 1266.0 - 1) * 100)
    assert first['comparison_reference_price'] == 813.90
    assert second['comparison_reference_price'] == 1266.0
    assert first['comparison_reference_date'] == second['comparison_reference_date'] == '2026-12-01'
    assert first['provider_raw_date'] == second['provider_raw_date'] == '20261201'
    assert first['night_end_date'] == second['night_end_date'] == '2026-12-02'
    assert second['period_statuses'] == {'W': 'IN_PROGRESS', 'M': 'IN_PROGRESS'}
    custody = output['night_futures']['custody']
    assert custody['original_count'] == 7
    originals = tmp_path / '0730' / custody['root']
    audit = json.loads((originals / 'admission.json').read_bytes())
    assert custody['sha256'] == digest(audit)
    assert len(audit['attempts']) == 8 and not any(
        b'synthetic-memory-only-bearer' in p.read_bytes() for p in originals.rglob('*') if p.is_file())

    saved, _ = replay_kis_night_admissions(originals, admission_sha256=custody['sha256'])
    assert saved['observations']['KOSPI200']['reference_session'] == 'NIGHT'
    market, summary = render(output, wire.at)
    assert '합성 · 코스피200 야간선물 종가 840.05pt' in market
    assert '12/01 18:00~12/02 06:00 KST 완료' in market
    assert '같은 계약 직전 야간 종가(2026-12-01 종료) 813.90pt 대비 +3.21%' in market
    assert '같은 계약 직전 야간 종가(2026-12-01 종료) 1,266.00pt 대비 -1.82%' in market
    assert '주봉 진행 중 / 월봉 진행 중' in market
    assert '장전 현재 선물 미확보' in market
    assert '한국 완료 야간선물' in summary and '직전 야간 종가 대비 +3.21%' in summary

    us_wire = OpeningWire(at=datetime.fromisoformat('2026-12-02T22:30:00+09:00'))
    replay = run(tmp_path, us_wire, market='us')
    assert replay['requests'] == {} and us_wire.calls == []
    assert replay['night_futures']['maximum_physical_http'] == 0
    assert [row['observation_origin'] for row in replay['market']] == ['REUSED_ORIGINAL', 'REUSED_ORIGINAL']
    assert [row['observation_timestamp'] for row in replay['market']] == [
        row['observation_timestamp'] for row in output['market']]

    disabled = OpeningWire(at=AT + timedelta(minutes=5))
    cached = run(tmp_path, disabled, enabled=False)
    assert cached['requests'] == {} and disabled.calls == []
    assert cached['night_futures']['maximum_physical_http'] == 0
    assert [row['observation_origin'] for row in cached['market']] == ['REUSED_ORIGINAL', 'REUSED_ORIGINAL']


@pytest.mark.parametrize('status', [401, 403, 429])
@pytest.mark.parametrize('cached', [False, True])
def test_opening_provider_stop_counts_only_wire_calls_and_preserves_cache(tmp_path, status, cached):
    class ProviderStopWire(OpeningWire):
        def respond(self, request):
            response = super().respond(request)
            if self.calls[-1] == 'KOSPI200:D':
                return httpx.Response(status, json={'rt_cd': '1'})
            return response

    original = None
    if cached:
        seed = run(tmp_path, OpeningWire(at=AT-timedelta(minutes=5), failed_slots={'KOSPI200:D'}))
        base = tmp_path / '0725' / seed['night_futures']['custody']['root']
        original = next(row for row in json.loads((base / 'admission.json').read_bytes())['admissions']
                        if row['slot'] == 'KOSDAQ150:D')
    wire = ProviderStopWire()
    output = run(tmp_path, wire)
    proof = output['night_futures']
    destination = tmp_path / '0730' / proof['custody']['root']
    admission = json.loads((destination / 'admission.json').read_bytes())
    assert wire.calls == (['auth', 'KOSPI200:D'] if cached else ['master', 'auth', 'KOSPI200:D'])
    assert output['requests']['kis_night_rest'] == proof['physical_http'] == admission['physical_http'] == len(wire.calls)
    assert [row['slot'] for row in admission['attempts']] == wire.calls
    assert admission['attempts'][-1]['status'] == f'HTTP_{status}_PROVIDER_STOP'
    if cached:
        reused = next(row for row in admission['admissions'] if row['slot'] == 'KOSDAQ150:D')
        assert reused == dict(original, mode='REUSED_ORIGINAL')
        assert [(row['series'], row['value'], row['observation_origin']) for row in output['market']] == [
            (KOSDAQ, 1243.0, 'REUSED_ORIGINAL')]
    else:
        assert not output['market']
        assert all(proof['coverage'][slot] == NOT_DISPATCHED_PROVIDER_STOP for slot in FULL_SLOTS[3:])


@pytest.mark.parametrize(('failed_slot', 'markets', 'periods'), [
    ('KOSDAQ150:D', (KOSPI,), {'W', 'M'}),
    ('KOSDAQ150:W', (KOSPI, KOSDAQ), set()),
])
def test_failed_kis_product_or_period_keeps_independent_results(tmp_path, failed_slot, markets, periods):
    wire = OpeningWire(failed_slots={failed_slot})
    output = run(tmp_path, wire)
    assert output['requests'] == {'kis_night_rest': 8}
    assert output['night_futures']['coverage'][failed_slot] != 'CAPTURED'
    assert 'KOSDAQ150:M' in wire.calls
    assert tuple(row['series'] for row in output['market']) == markets
    unavailable = [row for row in output['coverage']
                   if row.get('reason') == 'ELIGIBLE_COMPLETED_NIGHT_UNAVAILABLE']
    market, summary = render(output, wire.at)
    if periods:
        missing, = unavailable
        assert missing['series'] == KOSDAQ and set(missing['period_statuses']) == periods
        assert '코스닥150 야간선물 완료 종가 자료 부족' in market and '코스닥150 야간선물 완료 종가 자료 부족' in summary
    else:
        assert not unavailable
        assert output['market'][1]['period_statuses'] == {'W': None, 'M': 'IN_PROGRESS'}
        assert '주봉 미확인 / 월봉 진행 중' in market


def test_missing_comparison_does_not_block_eligible_close(tmp_path):
    wire = OpeningWire(prior_close=False)
    output = run(tmp_path, wire)
    assert [row['value'] for row in output['market']] == [840.05, 1243.00]
    assert all(row['change_pct'] is None for row in output['market'])
    market, summary = render(output, wire.at)
    assert '동일 계약 비교 종가 미확보' in market and '코스피200 야간선물 종가 840.05pt' in summary


def test_flag_off_does_not_substitute_another_provider_for_absent_kis(tmp_path):
    wire = OpeningWire()
    output = run(tmp_path, wire, enabled=False)
    assert not output['market'] and not output['requests'] and not wire.calls
    market, summary = render(output, wire.at)
    for text in (market, summary):
        assert '코스피200 야간선물 완료 종가 자료 부족' in text
        assert '코스닥150 야간선물 완료 종가 자료 부족' in text


def test_saved_legacy_comparison_renders_archive_but_is_not_an_opening_fallback(tmp_path, monkeypatch):
    source = run(tmp_path / 'capture', OpeningWire())['market'][0]
    old = dict(source, observation_origin='SAVED_REGULAR', comparison_reference_session='DAY',
               comparison_reference_price=800.0, change_pct=(840.05 / 800.0 - 1) * 100)
    assert '같은 계약 주간 종가 800.00pt 대비 +5.01%' in _completed_night_market_line(old)
    monkeypatch.setattr('app.services.preopen_sources._stored_market', lambda *_: {KOSPI: old})
    later = OpeningWire(at=AT + timedelta(minutes=5))
    opening = run(tmp_path / 'cache-unavailable', later, network=False)
    current, = opening['market']
    assert current['value'] == 840.05 and current['change_pct'] is None
    assert 'comparison_reference_session' not in current
    assert old['comparison_reference_session'] == 'DAY' and not later.calls


def test_late_original_is_not_retroactive_even_in_the_same_completed_session(tmp_path):
    late_wire = OpeningWire(at=datetime.fromisoformat('2026-12-02T08:52:00+09:00'))
    assert len(run(tmp_path, late_wire)['market']) == 2
    for early in (AT, datetime.fromisoformat('2026-12-02T08:10:00+09:00')):
        early_wire = OpeningWire(at=early)
        result = run(tmp_path, early_wire, network=False, destination=False)
        assert not result['market'] and not early_wire.calls
        assert result['night_futures']['physical_http'] == 0
