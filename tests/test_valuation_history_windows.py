from copy import deepcopy
from datetime import date, timedelta

import pytest

from app.services.kr_valuation_archive import ARCHIVE_KIND, VERSION, completed_calendar_weeks
from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range
from app.services.unified_snapshot_contract import digest
from app.services.valuation_history_windows import summarize_kr_pit_windows


def audit(*, valid, listing=None):
    assessment = date(2026, 12, 3)
    first = listing or date(2021, 12, 3)
    _, calendar = _calendar_for_range('KR', start=first, end=assessment + timedelta(days=3))
    dates = [week[-1].isoformat() for week in completed_calendar_weeks(calendar, first, assessment)]
    rows = []
    for index, day in enumerate(dates):
        row = dict(week_end_session=day, status='MISSING')
        if valid(index, len(dates)):
            row.update(status='VALID', session=day, multiple=1.0, filing_period_end='2021-09-30',
                       version_ref='a' * 64, price_ref='b' * 64)
        rows.append(row)
    summary = dict(coverage=dict(valid_weeks=sum(row['status'] == 'VALID' for row in rows)))
    return dict(contract=VERSION, source_kind=ARCHIVE_KIND, identity={'currency': 'KRW', 'ticker': '123456'},
                listed_from=listing.isoformat() if listing else None,
                completed_week_count=len(rows), assessment_session=assessment.isoformat(),
                dataset_frozen_at='2026-12-03T06:45:00+00:00',
                weeks={'PBR': {'METHOD': rows}}, methods={'PBR': {'METHOD': summary}})


def windows(original):
    result = summarize_kr_pit_windows(original, expected_audit_sha256=digest(original))
    assert result['historical_preferred_authorized'] is False
    assert result['source_audit_sha256'] == digest(original)
    return result['methods']['PBR']['METHOD']['windows']


def test_recent_covered_does_not_fill_long_window_or_promote_single_filing_version():
    short, medium, long = windows(audit(valid=lambda index, size: index >= size - 52))
    assert (short['valid_weeks'], short['expected_weeks']) == (52, 52)
    assert short['scope'] == 'SHORT_WINDOW' and short['state'] == 'WINDOW_COVERED'
    assert short['distinct_filing_versions'] == 1 and short['max_weeks_per_version'] == 52
    assert medium['state'] == long['state'] == 'WINDOW_INSUFFICIENT'
    assert (long['valid_weeks'], long['expected_weeks']) == (52, 261)
    assert long['additional_valid_weeks_for_80_percent'] == 157


def test_long_calendar_coverage_can_coexist_with_missing_recent_window():
    short, _, long = windows(audit(valid=lambda index, size: index < size - 37 or index == size - 1))
    assert short['state'] == 'WINDOW_INSUFFICIENT' and short['max_ineligible_weeks'] == 36
    assert long['state'] == 'WINDOW_COVERED' and long['valid_weeks'] == 225


def test_listing_floor_and_partial_current_week_do_not_count():
    short, medium, long = windows(audit(valid=lambda index, size: True, listing=date(2026, 10, 12)))
    assert short['first_completed_session'] == '2026-10-16'
    assert short['last_completed_session'] == '2026-11-27'
    assert short['expected_weeks'] == medium['expected_weeks'] == long['expected_weeks'] == 7
    assert long['state'] == 'WINDOW_INSUFFICIENT'


def test_deleted_missing_row_cannot_increase_coverage_and_audit_is_pinned():
    original = audit(valid=lambda index, size: index > 0)
    changed = deepcopy(original)
    changed['weeks']['PBR']['METHOD'].pop(0)
    with pytest.raises(ValueError, match='original_audit_pin_required'):
        summarize_kr_pit_windows(changed, expected_audit_sha256=digest(original))
    with pytest.raises(ValueError, match='calendar_rows_mismatch'):
        windows(changed)
