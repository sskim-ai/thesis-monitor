"""Current replay must share the existing owner date basis, not UTC date."""
from datetime import datetime
import unittest

from app.services.fresh_event_carrier import _event_in_current_window


class EventCurrentWindowTest(unittest.TestCase):
    def check(self, day, published, *, cutoff='2026-12-23T07:00:08.280962+00:00', expected=True):
        self.assertEqual(_event_in_current_window(
            {'date': day, 'published_at': published},
            cutoff=datetime.fromisoformat(cutoff), lookback_days=3), expected)

    def test_kr_lower_boundary_crosses_utc_midnight(self):
        self.check('2026-12-20', '2026-12-19T23:12:00+00:00')

    def test_kr_old_provider_date_rejected(self):
        self.check('2026-12-19', '2026-12-19T14:59:59+00:00', expected=False)

    def test_us_utc_lower_boundary(self):
        self.check('2026-12-20', '2026-12-20T00:00:00+00:00')

    def test_us_negative_offset_provider_date_remains_stale(self):
        self.check('2026-12-19', '2026-12-20T04:30:00+00:00', expected=False)

    def test_us_negative_offset_provider_date_eligible(self):
        self.check('2026-12-20', '2026-12-21T04:30:00+00:00')

    def test_exact_cutoff_accepted(self):
        self.check('2026-12-23', '2026-12-23T07:00:08.280962+00:00')

    def test_future_same_date_rejected(self):
        self.check('2026-12-23', '2026-12-23T07:00:08.280963+00:00', expected=False)

    def test_future_provider_date_rejected(self):
        self.check('2026-12-24', '2026-12-23T16:00:00+00:00', expected=False)

    def test_naive_timestamp_rejected(self):
        self.check('2026-12-20', '2026-12-20T08:12:00', expected=False)

    def test_persisted_date_rechecked_against_current_cutoff(self):
        self.check('2026-12-20', '2026-12-19T23:12:00+00:00',
                   cutoff='2026-12-24T07:00:08.280962+00:00', expected=False)

    def test_missing_provider_date_not_admitted(self):
        with self.assertRaises(KeyError):
            _event_in_current_window({'published_at': '2026-12-20T00:00:00+00:00'},
                                     cutoff=datetime.fromisoformat('2026-12-23T07:00:00+00:00'),
                                     lookback_days=3)
