"""Display-boundary checks using retained US amounts, with no model/source run."""
from copy import deepcopy
import json
from pathlib import Path
import socket

import pytest

from app.services.detailed_stock_message_v2 import _cited_filing_rows
from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.reported_absolute_display import numeric_bindings, presentation_rows
from app.services.unified_snapshot_contract import digest


RETAINED = json.loads((Path(__file__).parent / 'fixtures/us_20261212_cited_absolute_display.json').read_text())['rows']
BY_TICKER = {row['ticker']: row for row in RETAINED}


@pytest.fixture(autouse=True)
def no_external(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('reported-amount display checks are offline')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'getaddrinfo', denied)


def selected_refs(saved):
    output, context = saved['output'], saved['context']
    refs = list(output['valuation_context'].get('business_evidence_refs', ()))
    refs.extend(output.get('reason_evidence_refs', ()))
    refs.extend(ref for method in output.get('economic_price_review', {}).get('method_reviews', {}).values()
                for ref in method['evidence_refs'])
    axes = context['economic_context']['business_reason_refs']
    refs.extend(ref for axis in ('overall', 'holder') for ref in axes.get(axis, ()))
    return list(dict.fromkeys(refs))


@pytest.mark.parametrize('saved', RETAINED, ids=lambda row: row['ticker'])
def test_cited_absolute_amounts_keep_exact_source_values_and_local_numeric_binding(saved):
    before = digest(saved)
    cited = selected_refs(saved)
    observations = {row['ref_id']: row for row in saved['context']['economic_context']['observations']}
    expected = set(cited) & set(observations)
    bindings = numeric_bindings(saved['context'], cited, saved['source'])
    assert {row['fact']['fact_id'] for row in bindings} == expected
    for binding in bindings:
        reg, fact, record = binding['registry'], binding['fact'], binding['record']
        assert reg['fact_id'] == record['normalized_hash']
        assert reg['value'] == record['value'] == observations[reg['fact_id']]['observation']['value']
        assert reg['unit'] == record['unit']
        assert reg['registered'] and reg['prose_allowed']
        assert fact['overall_direction_use'] is False and fact['valuation_denominator_eligible'] is False
        assert reg['canonical_display_value'] in reg['approved_display_variants']
    old = _cited_filing_rows(saved['context'], saved['output'], saved['source'])
    new = _cited_filing_rows(saved['context'], saved['output'], saved['source'], investor_clarity=True)
    assert old == []  # This fixture contains only the actual ABS-context excerpts.
    assert {ref for row in new for ref in row.source_fact_ids} == expected
    assert {key for row in new for key in row.numeric_registry_keys} == {ref + ':fields.value' for ref in expected}
    assert not any('FCF' in row.text or '연환산' in row.text for row in new)
    assert digest(saved) == before


def test_all_nineteen_selected_observations_from_ten_stocks_are_visible_once():
    counts = [len(numeric_bindings(row['context'], selected_refs(row), row['source'])) for row in RETAINED]
    assert sum(counts) == 19 and sum(bool(count) for count in counts) == 10


@pytest.mark.parametrize('ticker,expected,forbidden', [
    ('GOOGL', ('영업현금흐름 127,149백만 USD / 유형자산 취득 현금지출 131,953백만 USD',
               '2026-01-01~2026-09-30 누적', 'SEC 회사 전체'), ('연결', '연간')),
    ('MU', ('89,675백만 USD', '30,712백만 USD', '2025-08-29~2026-09-03 연간'), ('분기',)),
    ('WULF', ('-178.948백만 USD', '2,230.788백만 USD', '1,602.127백만 USD'), ('잉여현금흐름',)),
    ('SNDK', ('영업현금흐름 6,363백만 USD / 자사주 매입 현금지출 5,000백만 USD',
              '2026-07-04~2026-10-02 분기'), ('유형자산',)),
    ('RXRX', ('현금및현금성자산 잔액 549.853백만 USD', '2026-09-30 시점',
              '영업현금흐름 -264.454백만 USD', '2026-01-01~2026-09-30 누적'), ('잉여현금흐름',)),
    ('IBM', ('공시 희석 EPS 2.3 USD/shares', '공시 희석 EPS 1.84 USD/shares',
             '2026-07-01~2026-09-30 분기', '2025-07-01~2025-09-30 분기'), ('TTM',)),
])
def test_original_sign_period_scope_and_metric_meaning(ticker, expected, forbidden):
    saved = BY_TICKER[ticker]
    rows = presentation_rows(saved['context'], selected_refs(saved), saved['source'])
    text = '\n'.join(row['text'] for row in rows)
    assert all(part in text for part in expected)
    assert not any(part in text for part in forbidden)
    assert len(rows) == (2 if ticker in {'WULF', 'RXRX', 'IBM'} else 1)


@pytest.mark.parametrize('changed', ['value', 'period_end', 'unit', 'statement_basis', 'source_document_id'])
def test_changed_context_observation_cannot_borrow_an_original_numeric_binding(changed):
    saved = deepcopy(BY_TICKER['GOOGL'])
    refs = selected_refs(saved)
    item = next(row for row in saved['context']['economic_context']['observations'] if row['ref_id'] in refs)
    item['observation'][changed] = 0 if changed == 'value' else 'changed'
    bound = numeric_bindings(saved['context'], refs, saved['source'])
    assert item['ref_id'] not in {row['fact']['fact_id'] for row in bound}


def test_missing_source_or_uncited_observations_never_create_a_zero_or_extra_amount():
    saved = deepcopy(BY_TICKER['GOOGL'])
    refs = selected_refs(saved)
    assert numeric_bindings(saved['context'], [], saved['source']) == []
    saved['source']['projection']['fields'] = []
    saved['source']['packet']['stocks'][0]['reported_absolute_context_fields'] = []
    assert numeric_bindings(saved['context'], refs, saved['source']) == []
    assert presentation_rows(saved['context'], refs, saved['source']) == []


@pytest.mark.parametrize('metric,unit', [('unknown_metric', 'USD'), ('diluted_eps', 'USD'),
                                         ('operating_cashflow', 'shares')])
def test_display_registry_rejects_unsupported_metric_unit_pairs(metric, unit):
    entry = build_numeric_registry([dict(fact_id='display-only', fact_type='reported_absolute_display',
        fields=dict(metric=metric, value=1, unit=unit))])[0]
    assert entry['registered'] is False and entry['prose_allowed'] is False
    assert entry['canonical_display_value'] is None


def test_display_scale_preserves_integer_precision_and_negative_values():
    amount = 9_007_199_254_740_993
    entries = build_numeric_registry([dict(fact_id='display-only', fact_type='reported_absolute_display',
        fields=dict(metric='operating_cashflow', value=-amount, unit='USD', currency='USD'))])
    assert entries[0]['value'] == -amount
    assert entries[0]['canonical_display_value'] == '-9,007,199,254.740993백만 USD'
    assert entries[0]['approved_display_variants'] == [entries[0]['canonical_display_value']]
