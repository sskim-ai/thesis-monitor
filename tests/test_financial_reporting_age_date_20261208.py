"""Focused regression tests. No database, network, or Source admission."""
import copy
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase, mock

from app.services.bounded_financial_projection import financial_reporting_age_date
from app.services.financial_freshness_service import FinancialFreshnessService
from app.services import fresh_financial_stock_owner as owner
from app.services.canonical_business_quality_owner import MISSING


def dt(s):
    return datetime.fromisoformat(s)


def age_day(market, instant):
    return financial_reporting_age_date(market=market, cutoff=dt(instant))


def row(period=date(2026, 6, 30), filing=date(2026, 9, 14), ticker='FIXTURE'):
    return SimpleNamespace(ticker=ticker, financial_period_end=period, financials_as_of=period,
        filing_date=filing, reported_date=None, snapshot_type='full_statement',
        period_mapping_validation_failed=False, financial_statement_basis_warning=False,
        financial_hard_errors='[]', quality_warnings=None)


class CalendarTests(TestCase):
    def test_real_morning_cutoff(self):
        self.assertEqual(age_day('us','2026-12-07T23:10:07.740808+00:00'),date(2026,12,7))

    def test_real_backfill_cutoff(self):
        self.assertEqual(age_day('us','2026-12-08T02:16:53.769541+00:00'),date(2026,12,7))

    def test_new_york_winter_midnight(self):
        self.assertEqual(age_day('us','2026-12-08T04:59:59+00:00'),date(2026,12,7))
        self.assertEqual(age_day('us','2026-12-08T05:00:00+00:00'),date(2026,12,8))

    def test_new_york_summer_midnight(self):
        self.assertEqual(age_day('us','2026-07-08T03:59:59+00:00'),date(2026,7,7))
        self.assertEqual(age_day('us','2026-07-08T04:00:00+00:00'),date(2026,7,8))

    def test_spring_dst_date(self):
        for at in ('2026-03-08T06:59:59+00:00','2026-03-08T07:00:00+00:00'):
            self.assertEqual(age_day('us',at),date(2026,3,8))

    def test_fall_dst_date(self):
        for at in ('2026-11-01T05:59:59+00:00','2026-11-01T06:00:00+00:00'):
            self.assertEqual(age_day('us',at),date(2026,11,1))

    def test_seoul_midnight(self):
        self.assertEqual(age_day('kr','2026-12-07T14:59:59+00:00'),date(2026,12,7))
        self.assertEqual(age_day('kr','2026-12-07T15:00:00+00:00'),date(2026,12,8))

    def test_same_instant_different_serialization(self):
        for market in ('kr','us'):
            self.assertEqual(age_day(market,'2026-12-08T02:16:53+00:00'),
                             age_day(market,'2026-12-08T11:16:53+09:00'))

    def test_bridge_market_not_target_market(self):
        instant='2026-12-08T02:16:53+00:00'
        self.assertEqual(age_day('kr',instant),date(2026,12,8))
        self.assertEqual(age_day('us',instant),date(2026,12,7))

    def test_no_naive_or_non_datetime(self):
        for at in (datetime(2026,12,8),date(2026,12,8),'2026-12-08'):
            with self.subTest(at=at), self.assertRaisesRegex(ValueError,'aware_cutoff_required'):
                financial_reporting_age_date(market='us',cutoff=at)

    def test_no_unknown_market_fallback(self):
        for market in ('US','JP','',None):
            with self.subTest(market=market), self.assertRaisesRegex(ValueError,'market_unsupported'):
                age_day(market,'2026-12-08T02:00:00+00:00')


class FreshnessTests(TestCase):
    def assess(self, market, instant, r=None):
        # The actual freshness owner remains unchanged. Only the test setting
        # is fixed to the confirmed operating 160-day value.
        with mock.patch('app.services.financial_freshness_service.get_settings',
                        return_value=SimpleNamespace(financial_reporting_cadence_days=160)):
            return FinancialFreshnessService._assess_loaded([], [r or row()],
                       today=age_day(market,instant))

    def test_original_utc_false_stale(self):
        # Control: the original UTC calendar interpretation really was stale.
        with mock.patch('app.services.financial_freshness_service.get_settings',
                        return_value=SimpleNamespace(financial_reporting_cadence_days=160)):
            old=FinancialFreshnessService._assess_loaded([], [row()],today=date(2026,12,8))
        self.assertEqual(old.full_financial_freshness,'stale')
        self.assertEqual(self.assess('us','2026-12-08T02:16:53.769541+00:00').full_financial_freshness,'current')

    def test_159_160_161_us(self):
        for at,age,expected in [('2026-12-06T05:00:00+00:00',159,'current'),
                               ('2026-12-07T05:00:00+00:00',160,'current'),
                               ('2026-12-08T05:00:00+00:00',161,'stale')]:
            with self.subTest(age=age):
                self.assertEqual((age_day('us',at)-date(2026,6,30)).days,age)
                self.assertEqual(self.assess('us',at).full_financial_freshness,expected)

    def test_159_160_161_kr(self):
        for at,age,expected in [('2026-12-05T15:00:00+00:00',159,'current'),
                               ('2026-12-06T15:00:00+00:00',160,'current'),
                               ('2026-12-07T15:00:00+00:00',161,'stale')]:
            with self.subTest(age=age):
                self.assertEqual((age_day('kr',at)-date(2026,6,30)).days,age)
                self.assertEqual(self.assess('kr',at).full_financial_freshness,expected)

    def test_no_ticker_exception(self):
        for ticker in ('WRD','UNRELATED-US','000001','UNRELATED-KR'):
            with self.subTest(ticker=ticker):
                self.assertEqual(self.assess('us','2026-12-08T02:16:53+00:00',row(ticker=ticker)).full_financial_freshness,'current')
                self.assertEqual(self.assess('us','2026-12-08T05:00:00+00:00',row(ticker=ticker)).full_financial_freshness,'stale')

    def test_invalid_period_chronology_still_withheld(self):
        result=self.assess('us','2026-12-08T02:16:53+00:00',row(filing=date(2026,6,29)))
        self.assertEqual(result.full_financial_freshness,'unavailable')

    def test_genuine_stale_unchanged(self):
        r=row(period=date(2025,12,31),filing=date(2026,3,1))
        for market in ('kr','us'):
            self.assertEqual(self.assess(market,'2026-12-08T02:16:53+00:00',copy.deepcopy(r)).full_financial_freshness,'stale')


class DiagnosticTests(TestCase):
    def setUp(self):
        self.projection={'freshness':{'latest_full_period':'2026-06-30','latest_full_filing_date':'2026-09-14','full_financial_freshness':'stale'},'comparison_applicability':{'state':'QUALITY_EXPECTED_OWNER_OUTPUT_MISSING'},'quality_bundles':[], 'denials':[{'reason':'EXISTING_FINANCIAL_FRESHNESS_STALE'}]}
        self.fp={'ticker':'SUBJECT','market':'us','cutoff':'2026-12-08T02:16:53+00:00','security':{'canonical_security_id':'S'}}

    def invoke(self, plan=None, bridge=None, source_ticker='SUBJECT'):
        return owner._derive_fresh_with_admission_diagnostic(projection=self.projection,
              facts=[], fp=self.fp, run_id='fixture', source_ticker=source_ticker,
              bridge=bridge, source_plan=plan or self.fp)

    def test_exact_error_remains_stop_with_local_age(self):
        before=copy.deepcopy(self.projection)
        with mock.patch.object(owner,'derive_fresh',side_effect=ValueError(MISSING)):
            with self.assertRaises(owner.BusinessMandatorySourceIncomplete) as ctx:
                self.invoke()
        d=ctx.exception.source_context['business_quality_admission']
        self.assertEqual((d['period_age_as_of'],d['period_age_days']),('2026-12-07',160))
        self.assertEqual(d['period_age_basis'],'SOURCE_MARKET_LOCAL_DATE')
        self.assertEqual(ctx.exception.source_context['ticker'],'SUBJECT')
        self.assertEqual(self.projection,before)

    def test_bridge_age_uses_actual_issuer_source_plan(self):
        p=dict(self.fp,market='kr',ticker='ISSUER')
        with mock.patch.object(owner,'derive_fresh',side_effect=ValueError(MISSING)):
            with self.assertRaises(owner.BusinessMandatorySourceIncomplete) as ctx:
                self.invoke(plan=p,bridge={'test':True},source_ticker='ISSUER')
        d=ctx.exception.source_context['business_quality_admission']
        self.assertEqual((d['source_market'],d['period_age_as_of'],d['period_age_days']),('kr','2026-12-08',161))

    def test_other_errors_not_translated(self):
        for reason in (MISSING+':comparison_absence_owner_missing','source_hash_mismatch','fresh_quality_generation_or_subject_mismatch'):
            exc=ValueError(reason)
            with mock.patch.object(owner,'derive_fresh',side_effect=exc):
                with self.assertRaises(ValueError) as ctx:self.invoke()
            self.assertIs(ctx.exception,exc)

    def test_positive_owner_return_unchanged(self):
        sentinel=object()
        with mock.patch.object(owner,'derive_fresh',return_value=sentinel) as call:
            self.assertIs(self.invoke(),sentinel)
            self.assertIs(call.call_args.kwargs['projection'],self.projection)

    def test_missing_diagnostic_period_does_not_hide_stop(self):
        self.projection['freshness']['latest_full_period']=None
        with mock.patch.object(owner,'derive_fresh',side_effect=ValueError(MISSING)):
            with self.assertRaises(owner.BusinessMandatorySourceIncomplete) as ctx:self.invoke()
        self.assertIsNone(ctx.exception.source_context['business_quality_admission']['period_age_days'])
