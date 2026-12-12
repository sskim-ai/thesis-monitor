"""New display types/units leave historical fact registration unchanged."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.numeric_semantic_registry import build_numeric_registry


BASELINE = json.loads((Path(__file__).parent / 'fixtures/numeric_display_compatibility_20261212.json').read_text())


def test_existing_fact_types_keep_the_exact_previous_registry():
    assert build_numeric_registry(BASELINE['facts']) == BASELINE['expected_registry']


@pytest.mark.parametrize('fact_type,series', [('market_sector', 'SOXX'), ('market_style', 'RSP')])
def test_explicit_observation_unit_preserves_new_etf_levels_in_dollars(fact_type, series):
    fact = dict(fact_id='new-observation', fact_type=fact_type, fields=dict(
        series_code=series, level=123.45, observation_unit='usd', currency='USD'))
    entry = build_numeric_registry([fact])[0]
    assert entry['registered'] and entry['prose_allowed']
    assert entry['value'] == 123.45 and entry['unit'] == 'USD'
    assert entry['canonical_display_value'] == '$123.45'


@pytest.mark.parametrize('markers', [{}, {'currency': 'USD'}, {'observation_unit': 'usd'},
    {'observation_unit': 'index', 'currency': 'USD'}, {'observation_unit': 'usd', 'currency': 'KRW'}])
def test_no_usd_inference_for_missing_or_conflicting_original_unit(markers):
    fact = deepcopy(next(fact for fact in BASELINE['facts'] if fact['fact_type'] == 'market_sector'))
    fact['fields'].update(markers)
    level = next(row for row in build_numeric_registry([fact]) if row['field_path'] == 'fields.level')
    assert level['unit'] == 'index'
    assert level['canonical_display_value'] == '123.45'
