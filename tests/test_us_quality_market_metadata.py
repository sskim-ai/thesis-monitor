"""Use preserved ETF observations through numeric owners, without new prices."""
from copy import deepcopy
from datetime import date, datetime
import json
from pathlib import Path

import pytest

from app.services.market_display_plan import build_display_plan
from app.services.market_intelligence_service import _observation_fact
from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.preopen_market_summary import _relative_lines
from app.services.preopen_sources import saved_market_rows


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/us_quality_preopen_market_20261212.json').read_text())


def make_source(*, change=None):
    facts = []
    for case in FIXTURE['market_observations']:
        item = deepcopy(case['item'])
        if item['series_code'] == 'SOXX' and change:
            change(item)
        # The canonical US owner supplies these two fields from the retained
        # market component; the observation itself supplies date and numbers.
        fact = _observation_fact(item['series_code'], dict(item, provider='ohlcv_analyst'), date(2026, 12, 11))
        fact['as_of_date'] = datetime.fromisoformat(item['observed_at']).date().isoformat()
        fact['source'] = 'ohlcv_analyst'
        facts.append(fact)
    return dict(session=dict(market='us', assessment_date='2026-12-11',
                    latest_completed_regular_session_date='2026-12-11'),
                fact_catalog=facts, numeric_registry=build_numeric_registry(facts), night_futures=[])


def make_plan(source):
    return build_display_plan(source, market='us', assessment_date='2026-12-11',
        eligible_refs=[fact['fact_id'] for fact in source['fact_catalog']])


def saved(source, plan=None):
    rows = saved_market_rows(plan or make_plan(source), source)
    return {row['series']: dict(row, observation_origin='SAVED_REGULAR') for row in rows}


def test_actual_etf_metadata_remains_bound_to_same_observation_and_numeric_registry():
    source = make_source()
    before = deepcopy(source)
    rows = saved(source)
    for case in FIXTURE['market_observations']:
        item = case['item']
        row = rows[item['series_code']]
        assert row['value'] == item['value']
        assert row['change_pct'] == item['change_pct']
        assert row['unit'] == 'USD' and row['observation_unit'] == item['unit']
        assert row['observed_date'] == item['observed_at'][:10]
        assert row['previous_observed_date'] == item['raw_payload']['previous_observation_date']
        assert row['price_basis'] == 'adjusted_close'
        assert row['return_basis'] == item['raw_payload']['return_basis']
    assert rows['RSP']['value'] == 212.55 and rows['SOXX']['value'] == 134.252
    assert rows['RSP']['source_ref'] == 'market:style:RSP'
    assert rows['SOXX']['source_ref'] == 'market:sector:SOXX'
    text = '\n'.join(_relative_lines(rows))
    assert 'SOXX vs QQQ' in text and 'RSP vs SPY' in text
    assert '상대 비교 보류' not in text
    assert source == before


@pytest.mark.parametrize('change', [
    lambda item: item['raw_payload'].update(previous_observation_date=None),
    lambda item: item['raw_payload'].update(previous_observation_date='2026-12-09'),
    lambda item: item.update(unit=None),
    lambda item: item.update(unit='krw'),
    lambda item: item['raw_payload'].update(return_basis=None),
    lambda item: item.update(price_basis='unadjusted_close'),
])
def test_missing_or_different_original_comparison_basis_still_withholds_spread(change):
    rows = saved(make_source(change=change))
    text = '\n'.join(_relative_lines(rows))
    assert 'SOXX/QQQ 상대 비교 보류' in text
    assert 'SOXX vs QQQ ' not in text
    assert 'RSP vs SPY' in text


@pytest.mark.parametrize('field,value', [('value', 999), ('unit', 'index'),
    ('registered', False), ('prose_allowed', False), ('scope', 'stock')])
def test_new_saved_level_never_bypasses_the_existing_registry(field, value):
    source = make_source()
    plan = make_plan(source)
    row = next(row for row in source['numeric_registry']
               if row['fact_id'] == 'market:sector:SOXX' and row['field_path'] == 'fields.level')
    row[field] = value
    observed = saved(source, plan)['SOXX']
    assert observed['value'] is None and observed['unit'] is None
    assert 'SOXX/QQQ 상대 비교 보류' in '\n'.join(_relative_lines(saved(source, plan)))


def test_duplicate_or_missing_level_registry_does_not_choose_an_arbitrary_number():
    for duplicate in (False, True):
        source = make_source()
        plan = make_plan(source)
        row = next(row for row in source['numeric_registry']
            if row['fact_id'] == 'market:style:RSP' and row['field_path'] == 'fields.level')
        if duplicate:
            source['numeric_registry'].append(deepcopy(row))
        else:
            source['numeric_registry'].remove(row)
        assert saved(source, plan)['RSP']['value'] is None


def test_old_facts_do_not_acquire_missing_etf_level_unit_or_dates():
    source = make_source()
    for fact in source['fact_catalog']:
        fields = fact['fields']
        for name in ('observation_unit', 'return_basis', 'price_basis', 'adjustment_basis'):
            fields.pop(name, None)
        if fact['fact_type'] in {'market_sector', 'market_style'}:
            fields.pop('currency', None)
            fields.pop('previous_observation_date', None)
    source['numeric_registry'] = build_numeric_registry(source['fact_catalog'])
    before = deepcopy(source)
    rows = saved(source)
    for series in ('RSP', 'SOXX'):
        assert rows[series]['value'] is rows[series]['unit'] is rows[series]['previous_observed_date'] is None
        assert 'observation_unit' not in rows[series]
    assert 'SOXX/QQQ 상대 비교 보류' in '\n'.join(_relative_lines(rows))
    assert source == before
