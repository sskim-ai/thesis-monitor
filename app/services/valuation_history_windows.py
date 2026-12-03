"""Calendar windows over an already admitted weekly PIT audit.

These diagnostics do not change the eligibility of old candidates or authorize
using a short-window multiple as a long-term target.
"""

from calendar import monthrange
from collections import Counter
from datetime import date, timedelta
import math
import re

from app.services.kr_valuation_archive import ARCHIVE_KIND, VERSION, completed_calendar_weeks, valid_week_coverage
from app.services.price_structure_wave_fibonacci_v3_service import _calendar_for_range
from app.services.unified_snapshot_contract import digest
from scripts.m12co_entry_range_contract import MIN_HISTORY_OBSERVATIONS, MAX_HISTORY_LAG_DAYS


CONTRACT = 'valuation-completed-calendar-week-windows-v1'
WINDOW_YEARS = (1, 3, 5)
_AUDIT_STATES = {'VALID', 'MISSING', 'UNRESOLVED', 'CONFLICT', 'INAPPLICABLE'}
_SHA256 = re.compile(r'[a-f0-9]{64}')


def _floor(assessment, years, listing):
    year = assessment.year - years
    start = assessment.replace(year=year, day=min(assessment.day, monthrange(year, assessment.month)[1]))
    return max(start, listing) if listing is not None else start


def _valid_week(row, complete_week):
    if row['status'] != 'VALID':
        return False
    value = row.get('multiple')
    if (type(value) not in (int, float) or not math.isfinite(value) or value <= 0
            or date.fromisoformat(row['session']) not in complete_week
            or date.fromisoformat(row['filing_period_end']) > date.fromisoformat(row['session'])
            or not _SHA256.fullmatch(row.get('version_ref', ''))
            or not _SHA256.fullmatch(row.get('price_ref', ''))):
        raise ValueError('valuation_window_invalid_qualified_week')
    return True


def _max_gap(week_rows):
    longest = current = 0
    for row in week_rows:
        current = 0 if row['status'] == 'VALID' else current + 1
        longest = max(current, longest)
    return longest


def _window(years, rows, assessment):
    valid = [r for r in rows if r['status'] == 'VALID']
    count = len(rows)
    # The minimum counts scale from the existing 5-year count. Coverage still
    # uses the full completed-week calendar, including all nonqualified weeks.
    minimum = (MIN_HISTORY_OBSERVATIONS * years + 4) // 5
    thirds = []
    for ordinal in range(3):
        segment = rows[ordinal * count // 3:(ordinal + 1) * count // 3]
        thirds.append(dict(expected_weeks=len(segment), valid_weeks=sum(r['status'] == 'VALID' for r in segment)))
    versions = Counter(r['version_ref'] for r in valid)
    required = (4 * count + 4) // 5
    reasons = []
    if not valid_week_coverage(dict(target_weeks=count, valid_weeks=len(valid))):
        reasons.append('COMPLETED_WEEK_COVERAGE_INSUFFICIENT')
    if len(valid) < minimum:
        reasons.append('MINIMUM_VALID_WEEKS_NOT_MET')
    if any(r['expected_weeks'] and not r['valid_weeks'] for r in thirds):
        reasons.append('EMPTY_CALENDAR_THIRD')
    if valid and (assessment - date.fromisoformat(valid[-1]['session'])).days > MAX_HISTORY_LAG_DAYS:
        reasons.append('LAST_ELIGIBLE_WEEK_STALE')
    return dict(years=years, scope='SHORT_WINDOW' if years == 1 else 'HISTORICAL_WINDOW',
                state='WINDOW_COVERED' if not reasons else 'WINDOW_INSUFFICIENT',
                reasons=reasons, expected_weeks=count, valid_weeks=len(valid),
                valid_ratio=len(valid) / count if count else None, minimum_valid_weeks=minimum,
                required_for_80_percent=required, additional_valid_weeks_for_80_percent=max(0, required - len(valid)),
                thirds=thirds, max_ineligible_weeks=_max_gap(rows),
                distinct_filing_periods=len({r['filing_period_end'] for r in valid}),
                distinct_filing_versions=len(versions), max_weeks_per_version=max(versions.values(), default=0),
                first_completed_session=rows[0]['week_end_session'] if rows else None,
                last_completed_session=rows[-1]['week_end_session'] if rows else None,
                last_valid_session=valid[-1]['session'] if valid else None,
                price_authority=False)


def summarize_kr_pit_windows(audit, *, expected_audit_sha256):
    """Reconcile weekly rows against the exchange calendar and the frozen audit pin."""
    if (digest(audit) != expected_audit_sha256 or audit['contract'] != VERSION
            or audit['source_kind'] != ARCHIVE_KIND or audit['identity']['currency'] != 'KRW'):
        raise ValueError('valuation_window_original_audit_pin_required')
    assessment = date.fromisoformat(audit['assessment_session'])
    listing = date.fromisoformat(audit['listed_from']) if audit['listed_from'] else None
    floors = {years: _floor(assessment, years, listing) for years in WINDOW_YEARS}
    start = floors[5]
    weekend = assessment + timedelta(days=(6 - assessment.weekday()))
    _, calendar = _calendar_for_range('KR', start=min(start, weekend), end=max(start, weekend))
    weeks = completed_calendar_weeks(calendar, start, assessment)
    expected = [days[-1].isoformat() for days in weeks]
    if audit['completed_week_count'] != len(weeks):
        raise ValueError('valuation_window_completed_week_count_mismatch')
    methods = {}
    for metric, method_rows in sorted(audit['weeks'].items()):
        methods[metric] = {}
        for method, rows in sorted(method_rows.items()):
            if ([r['week_end_session'] for r in rows] != expected
                    or any(r['status'] not in _AUDIT_STATES for r in rows)):
                raise ValueError('valuation_window_calendar_rows_mismatch')
            valid = sum(_valid_week(r, days) for r, days in zip(rows, weeks, strict=True))
            if audit['methods'][metric][method]['coverage']['valid_weeks'] != valid:
                raise ValueError('valuation_window_original_count_mismatch')
            methods[metric][method] = dict(
                windows=[_window(years, [r for r in rows if date.fromisoformat(r['week_end_session']) >= floor],
                                 assessment) for years, floor in floors.items()],
                preserved_recent_52_valid=sum(r['status'] == 'VALID' for r in rows[-52:]))
    return dict(contract=CONTRACT, identity=audit['identity'], assessment_session=audit['assessment_session'],
                listed_from=audit['listed_from'], source_audit_sha256=expected_audit_sha256,
                dataset_frozen_at=audit['dataset_frozen_at'], methods=methods,
                historical_preferred_authorized=False)
