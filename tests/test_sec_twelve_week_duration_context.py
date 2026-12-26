"""Regression: 12-week Q1 supplemental context, without valuation authority."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from app.services.bounded_financial_projection import field_record
from app.services.reported_earnings_context import sec_duration_context, verified_sec_duration_comparatives
from app.services.sec_per_share_business_context import _period, comparable_periods
from app.services.unified_snapshot_contract import digest


SECURITY = {'canonical_company_id': 'issuer', 'canonical_security_id': 'common'}
PLAN = {'market': 'us', 'provider': 'sec_edgar', 'ticker': 'EXAMPLE', 'issuer': '123',
        'security': SECURITY, 'cutoff': '2026-12-26T00:00:00+00:00'}
FILING = {'accessionNumber': '0000000123-26-000001', 'filingDate': '2026-12-16',
          'reportDate': '2026-11-22', 'form': '10-Q'}
PROJECTION = {'plan_sha256': digest(PLAN)}
VIEW = {'selected_financial_owner': {'owner_type': 'direct_sec', 'monitored_security': 'EXAMPLE',
        'selected_projection_sha256': digest(PROJECTION), 'issuer_identity': '123'},
        'projection': PROJECTION, 'ticker': 'EXAMPLE', 'valuation_view': {'security_id': 'common'}}
RAW_SHA = 'f' * 64
CONCEPT = 'NetCashProvidedByUsedInOperatingActivities'


def facts(days=84, shift_days=364):
    ce = date.fromisoformat(FILING['reportDate'])
    cs = ce - timedelta(days=days - 1)
    def occurrence(start, end, value):
        return {'start': start.isoformat(), 'end': end.isoformat(), 'val': value,
                'accn': FILING['accessionNumber'], 'filed': FILING['filingDate'],
                'fy': 2027, 'fp': 'Q1', 'form': '10-Q'}
    return [occurrence(cs - timedelta(days=shift_days), ce - timedelta(days=shift_days), 40),
            occurrence(cs, ce, 50)]


def replay(rows, *, existing=(), projection_fields=(), unit='USD', filing=FILING):
    payload = {'cik': 123, 'facts': {'us-gaap': {CONCEPT: {'units': {unit: rows}}}}}
    return sec_duration_context(PLAN, filing, payload, RAW_SHA, field_builder=field_record,
        existing_fields=existing, projection_fields=projection_fields, projection_sha256=digest(PROJECTION))


def test_twelve_week_pair_admitted_only_for_supplemental_duration():
    items = facts()
    assert _period(items[1]) is None
    assert comparable_periods(items[1], items[0]) is None
    rows, _ = replay(items)
    assert [(r['current_prior_role'], r['value']) for r in rows] == [('current', 50), ('comparative', 40)]
    assert all(r['valuation_denominator_eligible'] is False and r['direction_eligible'] is False
               and r['valuation_or_recurring_profit_eligible'] is False for r in rows)
    proof = rows[1]['reported_duration_comparison']
    assert proof['comparison']['current']['duration_days'] == 84
    assert proof['comparison']['current']['reporting_calendar'] == 'REPORTED_FISCAL_12_WEEK_Q1'
    assert proof['comparison']['normalized_growth_eligible'] is False
    assert verified_sec_duration_comparatives(VIEW, {'reported_absolute_context_fields': rows}) == [rows[1]]


def test_preexisting_current_retained_byte_for_byte():
    items = facts()
    rows, _ = replay(items)
    current = rows[0]
    prior_only, _ = replay(items, existing=[current])
    assert prior_only == [rows[1]]
    assert prior_only[0]['reported_duration_comparison']['current_ref'] == current['normalized_hash']


@pytest.mark.parametrize('bad_shape', ['missing_prior', 'duplicate_prior', 'duplicate_current',
    'different_fy', 'different_fp', 'different_accn', 'different_filed', 'different_form',
    'invalid_unit', 'dimensioned_prior', 'nonnumeric_prior', 'shift_day', 'length_change'])
def test_twelve_week_rejects_nonqualifying_pair(bad_shape):
    items = facts()
    unit = 'USD'
    if bad_shape == 'missing_prior': items.pop(0)
    elif bad_shape == 'duplicate_prior': items.append(deepcopy(items[0]))
    elif bad_shape == 'duplicate_current': items.append(deepcopy(items[1]))
    elif bad_shape == 'different_fy': items[0]['fy'] = 2026
    elif bad_shape == 'different_fp': items[0]['fp'] = 'Q2'
    elif bad_shape == 'different_accn': items[0]['accn'] = 'OTHER'
    elif bad_shape == 'different_filed': items[0]['filed'] = '2026-12-17'
    elif bad_shape == 'different_form': items[0]['form'] = '10-K'
    elif bad_shape == 'invalid_unit': unit = 'EUR'
    elif bad_shape == 'dimensioned_prior': items[0]['dimensions'] = ['segment']
    elif bad_shape == 'nonnumeric_prior': items[0]['val'] = True
    elif bad_shape == 'shift_day': items = facts(shift_days=365)
    elif bad_shape == 'length_change': items[0]['start'] = (date.fromisoformat(items[0]['start']) - timedelta(days=7)).isoformat()
    rows, _ = replay(items, unit=unit)
    assert rows == []


@pytest.mark.parametrize('days', [91, 98])
def test_existing_fiscal_weeks_unchanged(days):
    items = facts(days=days)
    rows, _ = replay(items)
    assert len(rows) == 2
    assert rows[1]['reported_duration_comparison']['comparison'] == comparable_periods(items[1], items[0])
    assert verified_sec_duration_comparatives(VIEW, {'reported_absolute_context_fields': rows}) == [rows[1]]


def test_canonical_owner_precedence_and_binding():
    items = facts()
    rows, _ = replay(items, projection_fields=[{'metric': 'operating_cashflow',
        'source_document_id': FILING['accessionNumber'],
        'period_start': items[1]['start'], 'period_end': items[1]['end']}])
    assert rows == []
    rows, _ = replay(items)
    prior = deepcopy(rows[1])
    prior['reported_duration_comparison']['comparison']['prior']['duration_days'] = 91
    prior['normalized_hash'] = digest({k: v for k, v in prior.items() if k != 'normalized_hash'})
    assert verified_sec_duration_comparatives(VIEW, {'reported_absolute_context_fields': [rows[0], prior]}) == []
    assert verified_sec_duration_comparatives(VIEW, {'reported_absolute_context_fields': [rows[1]]}) == []
