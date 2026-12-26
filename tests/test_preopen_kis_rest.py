"""Offline-only P3 checks: a synthetic token and MockTransport, never live."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.services import preopen_kis_rest as rest
from app.services.kis_shared_token import ORIGIN, shared_store
from app.services.market_session import SEOUL, NEW_YORK
from app.services.preopen_retained_kis import SYNTHETIC
from app.services.preopen_source_capture import OpeningSourceCapture


class RestOpeningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.market = 'kr'
        self.now = datetime(2026, 12, 22, 8, 35, tzinfo=SEOUL)
        self.settings = SimpleNamespace(
            kis_app_key=SecretStr('fake-test-appkey-0123456789'),
            kis_app_secret=SecretStr('fake-test-appsecret-0123456789'),
            kis_secret_app_key=None,
            kis_shared_token_cache_dir=str(self.root / 'token'),
            kis_opening_rest_kr_mode='verified', kis_opening_rest_us_mode='verified',
            kis_opening_rest_kr_market_label='NXT', kis_opening_rest_us_pre_market_code='PTEST')
        self.token = 'fake-test-token-1234567890'
        self.credentials = ('fake-test-appkey-0123456789', 'fake-test-appsecret-0123456789')
        self.assertTrue(shared_store(self.settings).remember(self.token, self.credentials,
                        {'expires_in': 7200}, self.now))
        self.capture = OpeningSourceCapture(self.source, clock=lambda: self.now, settings=self.settings)
        self.calls = []
        self.remaining = 90

    def stock(self, ticker='005930', *, market=None, security_id=None):
        market = market or self.market
        return dict(ticker=ticker, preopen=dict(security=dict(ticker=ticker,
            canonical_company_id='issuer-' + ticker, canonical_security_id=security_id or 'security-' + ticker,
            country=market.upper(), exchange='KOSPI' if market == 'kr' else 'NASDAQ',
            security_type='common_stock', share_class='common')))

    def kr(self, trades=None, label='NXT', **extra):
        if trades is None:
            trades = [dict(stck_cntg_hour='083450', stck_pbpr='107000', cnqn='3')]
        return dict(rt_cd='0', output1={'rprs_mrkt_kor_name': label}, output2=trades, **extra)

    def us(self, trades=None, **extra):
        if trades is None:
            trades = [dict(khms=self.now.astimezone(SEOUL).strftime('%H%M%S'),
                           last='107.25', evol='5', mtyp='PTEST')]
        return dict(rt_cd='0', output1=trades, **extra)

    async def collect(self, *, rows=None, payload=None, status=200, capture=True, handler=None):
        if rows is None:
            rows = [self.stock('005930' if self.market == 'kr' else 'MU')]
        if payload is None:
            payload = self.kr() if self.market == 'kr' else self.us()
        result = dict(coverage=[], requests={}, source_receipts=self.capture.receipts)
        def mock(req):
            self.calls.append(req)
            if handler:
                return handler(req)
            return httpx.Response(status, json=payload)
        transport = httpx.MockTransport(mock)
        # Keep tests fast but exercise actual sequential per-symbol dispatch.
        with patch.object(rest, 'KIS_MIN_SPACING_SECONDS', 0):
            enabled = await rest.collect_kis_rest_opening(result, rows, market=self.market,
                opening_session=self.now.astimezone(rest._zone(self.market)).date(),
                cutoff=self.now + timedelta(seconds=90), settings=self.settings,
                capture=self.capture if capture else None, remaining=lambda: self.remaining,
                clock=lambda: self.now, transport=transport)
        return enabled, result

    def reason(self, result, status, reason):
        self.assertEqual(result['coverage'][0]['status'], status)
        self.assertEqual(result['coverage'][0]['reason'], reason)
        self.assertFalse(result.get('quotes'))

    def assert_captured(self, row):
        self.assertEqual(row['evidence_class'], SYNTHETIC)
        self.assertEqual(row['http_capture']['status'], 'ATTEMPTED')
        attempt, = row['http_capture']['attempts']
        reference, = row['http_receipts']
        self.assertEqual(attempt['receipt_sha256'], reference['receipt_sha256'])
        self.assertEqual(attempt['raw_sha256'], row['raw_sha256'])
        self.assertEqual(attempt['received_at'], row['received_at'])
        self.assertEqual(attempt['body_status'], 'RETAINED')
        self.assertEqual(attempt['receipt_status'], 'RETAINED')

    async def test_existing_owner_title_case(self):
        row = self.stock()
        row['preopen']['security'].update(security_type='Common Stock', exchange='KRX', share_class='005930')
        _, result = await self.collect(rows=[row])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(result['quotes']['005930'].share_basis_comparable)
        self.assertTrue(result['quotes']['005930'].observation_only)  # synthetic

    async def test_common_stock_no_optional_share_class(self):
        self.market = 'us'
        self.now = datetime(2026, 12, 22, 4, 15, tzinfo=NEW_YORK)
        shared_store(self.settings).remember(self.token, self.credentials, {'expires_in':7200}, self.now)
        row = self.stock('MU')
        row['preopen']['security']['share_class'] = None
        _, result = await self.collect(rows=[row], payload=self.us())
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(result['quotes']['MU'].share_basis_comparable)

    async def test_depositary_observation_only(self):
        self.market = 'us'
        self.now = datetime(2026, 12, 22, 4, 15, tzinfo=NEW_YORK)
        shared_store(self.settings).remember(self.token, self.credentials, {'expires_in':7200}, self.now)
        row = self.stock('SAMPLE')
        row['preopen']['security'].update(security_type='Depositary Receipt', share_class=None)
        _, result = await self.collect(rows=[row], payload=self.us())
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(result['quotes']['SAMPLE'].share_basis_comparable)
        self.assertTrue(result['quotes']['SAMPLE'].observation_only)

    async def test_missing_type_never_defaults_to_common(self):
        row = self.stock()
        del row['preopen']['security']['security_type']
        _, result = await self.collect(rows=[row])
        self.reason(result, 'NOT_QUERIED', 'KIS_SECURITY_IDENTITY_UNVERIFIED')
        self.assertEqual(self.calls, [])

    async def test_default_off(self):
        del self.settings.kis_opening_rest_kr_mode
        enabled, result = await self.collect()
        self.assertFalse(enabled)
        self.assertEqual(self.calls, [])
        self.assertEqual(result['coverage'], [])

    async def test_missing_capture_no_dispatch(self):
        enabled, result = await self.collect(capture=False)
        self.assertTrue(enabled)
        self.reason(result, 'NOT_QUERIED', 'KIS_CAPTURE_REQUIRED')
        self.assertEqual(self.calls, [])

    async def test_missing_token_no_dispatch(self):
        self.settings.kis_shared_token_cache_dir = str(self.root / 'missing')
        _, result = await self.collect()
        self.reason(result, 'NOT_QUERIED', 'KIS_SHARED_TOKEN_UNAVAILABLE')
        self.assertEqual(self.calls, [])

    async def test_outside_kr_opening_no_dispatch(self):
        self.now = self.now.replace(hour=8, minute=50)
        _, result = await self.collect()
        self.reason(result, 'NOT_QUERIED', 'KIS_OUTSIDE_OPENING_SESSION')
        self.assertEqual(self.calls, [])

    async def test_unverified_marker_no_dispatch(self):
        self.settings.kis_opening_rest_kr_market_label = 'KOSPI'
        _, result = await self.collect()
        self.reason(result, 'NOT_QUERIED', 'KIS_MARKET_CONTRACT_UNVERIFIED')
        self.assertEqual(self.calls, [])

    async def test_deadline_no_dispatch(self):
        self.remaining = 0
        _, result = await self.collect()
        self.reason(result, 'NOT_QUERIED', 'COLLECTION_DEADLINE_REACHED')
        self.assertEqual(self.calls, [])

    async def test_duplicate_identity_no_dispatch(self):
        _, result = await self.collect(rows=[self.stock(), self.stock('000660', security_id='security-005930')])
        self.reason(result, 'NOT_QUERIED', 'KIS_SECURITY_IDENTITY_UNVERIFIED')
        self.assertEqual(self.calls, [])

    async def test_kr_probe_representative_only_and_no_price(self):
        self.settings.kis_opening_rest_kr_mode = 'probe'
        _, result = await self.collect(rows=[self.stock(), self.stock('000660')])
        self.reason(result, 'UNAVAILABLE', 'KIS_PROBE_RETAINED_UNVERIFIED')
        self.assertEqual(result['coverage'][1]['reason'], 'KIS_REPRESENTATIVE_ONLY')
        self.assertEqual(result['requests'], {'kis': 1})
        self.assert_captured(result['coverage'][0])
        req, = self.calls
        self.assertEqual(str(req.url.copy_with(query=None)), ORIGIN + rest._KR_PATH)
        self.assertEqual(req.headers['tr_id'], 'FHPST01060000')
        self.assertEqual(dict(req.url.params), {'FID_COND_MRKT_DIV_CODE': 'NX',
                        'FID_INPUT_ISCD': '005930', 'FID_INPUT_HOUR_1': '083500'})
        self.assertEqual(req.headers['authorization'], 'Bearer ' + self.token)
        for file in self.source.iterdir():
            for value in (self.token, *self.credentials):
                self.assertNotIn(value.encode(), file.read_bytes())

    async def test_us_probe_only_micron(self):
        self.market = 'us'
        self.now = datetime(2026, 12, 22, 4, 35, tzinfo=NEW_YORK)
        self.assertTrue(shared_store(self.settings).remember(self.token, self.credentials,
                        {'expires_in': 7200}, self.now))
        self.settings.kis_opening_rest_us_mode = 'probe'
        _, result = await self.collect(rows=[self.stock('MU'), self.stock('NVDA')])
        self.reason(result, 'UNAVAILABLE', 'KIS_PROBE_RETAINED_UNVERIFIED')
        req, = self.calls
        self.assertEqual(str(req.url.copy_with(query=None)), ORIGIN + rest._US_PATH)
        self.assertEqual(req.headers['tr_id'], 'HHDFS76200300')
        self.assertEqual(dict(req.url.params), {'AUTH': '', 'EXCD': 'NAS', 'SYMB':'MU', 'TDAY':'1', 'KEYB':''})
        self.assert_captured(result['coverage'][0])

    async def test_verified_kr_observation_custody_and_latest(self):
        older = dict(stck_cntg_hour='083430', stck_pbpr='106500', cnqn='2')
        latest = dict(stck_cntg_hour='083459', stck_pbpr='107000', cnqn='1')
        _, result = await self.collect(payload=self.kr([older, latest]))
        quote = result['quotes']['005930']
        row = result['coverage'][0]
        self.assertEqual(row['status'], 'OBSERVED')
        self.assert_captured(row)
        self.assertTrue(quote.observation_only)  # MockTransport is never live.
        self.assertEqual(quote.market, 'kr')
        self.assertEqual(quote.currency, 'KRW')
        self.assertEqual(str(quote.value), '107000')
        self.assertTrue(quote.matches_coverage(row))
        self.assertEqual(quote.receipt_sha256, row['http_receipts'][0]['receipt_sha256'])

    async def test_verified_us_dst_converted_from_kst(self):
        self.market = 'us'
        # Shift the synthetic private token's timestamp; no actual token issuance.
        self.now = datetime(2026, 7, 21, 4, 35, tzinfo=NEW_YORK)
        self.assertTrue(shared_store(self.settings).remember(self.token, self.credentials,
                        {'expires_in': 7200}, self.now))
        _, result = await self.collect()
        quote = result['quotes']['MU']
        self.assertEqual(quote.observed_at.astimezone(NEW_YORK), self.now)
        self.assertEqual(quote.currency, 'USD')
        self.assertTrue(quote.observation_only)
        self.assertEqual(quote.max_age_seconds, 60)

    async def test_kr_explicit_wrong_market(self):
        _, result = await self.collect(payload=self.kr(label='KOSPI'))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_zero_quantity_not_trade(self):
        _, result = await self.collect(payload=self.kr([
            dict(stck_cntg_hour='083459', stck_pbpr='107000', cnqn='0')]))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_kr_wrong_explicit_date(self):
        _, result = await self.collect(payload=self.kr([
            dict(stck_cntg_hour='083459', stck_pbpr='107000', cnqn='2', stck_bsop_date='20261221')]))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_future_trade_rejected(self):
        _, result = await self.collect(payload=self.kr([
            dict(stck_cntg_hour='083501', stck_pbpr='107000', cnqn='2')]))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_ambiguous_same_time_last_rejected(self):
        _, result = await self.collect(payload=self.kr([
            dict(stck_cntg_hour='083459', stck_pbpr='107000', cnqn='2'),
            dict(stck_cntg_hour='083459', stck_pbpr='107500', cnqn='2')]))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_wrong_us_market_code(self):
        self.market = 'us'
        self.now = datetime(2026, 12, 22, 4, 35, tzinfo=NEW_YORK)
        self.assertTrue(shared_store(self.settings).remember(self.token, self.credentials,
                        {'expires_in': 7200}, self.now))
        _, result = await self.collect(payload=self.us([
            dict(khms='183459', last='107.15', evol='2', mtyp='RTEST')]))
        self.reason(result, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED')

    async def test_empty_verified_rows_no_trade(self):
        _, result = await self.collect(payload=self.kr([]))
        self.reason(result, 'NO_TRADE', 'NO_TRADE')

    async def test_stale_not_eligible_quote(self):
        _, result = await self.collect(payload=self.kr([
            dict(stck_cntg_hour='083359', stck_pbpr='107000', cnqn='2')]))
        self.reason(result, 'STALE', 'STALE')
        self.assertIn('observed_at', result['coverage'][0])
        self.assert_captured(result['coverage'][0])

    async def test_one_call_per_eligible_symbol(self):
        _, result = await self.collect(rows=[self.stock(), self.stock('000660')])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result['requests'], {'kis': 2})
        self.assertEqual(set(result['quotes']), {'005930', '000660'})
        self.assertTrue(all(len(r['http_capture']['attempts']) == 1 for r in result['coverage']))

    async def test_rate_limit_stops_following_symbols(self):
        _, result = await self.collect(rows=[self.stock(), self.stock('000660')], status=429)
        self.assertEqual(len(self.calls), 1)
        self.reason(result, 'FAILED', 'HTTP_429')
        self.assertEqual(result['coverage'][1]['reason'], 'RATE_LIMITED')

    async def test_permission_denied_stops_following_symbols(self):
        _, result = await self.collect(rows=[self.stock(), self.stock('000660')], status=403)
        self.assertEqual(len(self.calls), 1)
        self.reason(result, 'FAILED', 'HTTP_403')
        self.assertEqual(result['coverage'][1]['reason'], 'KIS_PERMISSION_DENIED')

    async def test_token_rejected_no_retry_or_synthetic_invalidation(self):
        _, result = await self.collect(rows=[self.stock(), self.stock('000660')],
                                       payload={'rt_cd':'1', 'msg_cd':'EGW00123'})
        self.assertEqual(len(self.calls), 1)
        self.reason(result, 'FAILED', 'KIS_SHARED_TOKEN_REJECTED')
        self.assertEqual(result['coverage'][1]['reason'], 'KIS_SHARED_TOKEN_UNAVAILABLE')
        self.assertEqual(shared_store(self.settings).valid(self.credentials, self.now), self.token)

    async def test_timeout_preserves_attempt(self):
        def fail(req):
            raise httpx.ReadTimeout('test timeout', request=req)
        _, result = await self.collect(handler=fail)
        self.reason(result, 'TIMEOUT', 'TIMEOUT')
        self.assertEqual(result['coverage'][0]['http_capture']['attempts'][0]['body_status'], 'NOT_RECEIVED')
        self.assertEqual(len(self.calls), 1)

    async def test_echoed_secret_never_retained(self):
        _, result = await self.collect(payload=self.kr(echo=self.token))
        self.reason(result, 'FAILED', 'KIS_CAPTURE_UNAVAILABLE')
        self.assertEqual(result['coverage'][0]['http_capture']['attempts'][0]['body_status'],
                         'WITHHELD_SENSITIVE_CONTENT')
        self.assertEqual(len(list(self.source.glob('body-*'))), 0)
        self.assertNotIn(self.token.encode(), next(self.source.glob('receipt-*')).read_bytes())

    async def test_tampered_body_refused(self):
        finish = self.capture.finish
        def tamper(outcome):
            result = finish(outcome)
            next(self.source.glob('body-*')).write_bytes(b'{}')
            return result
        self.capture.finish = tamper
        _, result = await self.collect()
        self.reason(result, 'FAILED', 'KIS_CAPTURE_UNAVAILABLE')


if __name__ == '__main__':
    unittest.main()
