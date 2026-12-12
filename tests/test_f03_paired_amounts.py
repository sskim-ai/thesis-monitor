"""Same-filing display pairs retain source amounts and model-citation meaning."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.reported_absolute_display import CONTRACT, PAIRED_CONTRACT, presentation_rows
from app.services.unified_snapshot_contract import digest


_SAVED = {row['ticker']: row for row in json.loads((Path(__file__).parent /
    'fixtures/us_20261212_cited_absolute_display.json').read_text())['rows']}


def _case(ticker='CORZ'):
    return deepcopy(_SAVED[ticker])


def _observation(case, metric):
    return next(row for row in case['context']['economic_context']['observations']
                if row['observation']['metric'] == metric)


def _display(case, refs, *, include_paired=True):
    return presentation_rows(case['context'], refs, case['source'], include_paired=include_paired)


def _replace_record(case, metric, **changes):
    """Create one internally consistent alternative in a disposable fixture copy."""
    observation = _observation(case, metric)
    old_ref = observation['ref_id']
    stock = case['source']['packet']['stocks'][0]
    lists = [case['source']['projection']['fields'], stock['reported_absolute_context_fields']]
    old_record = next(row for rows in lists for row in rows if row['normalized_hash'] == old_ref)
    replacement = deepcopy(old_record)
    replacement.update(changes)
    replacement['normalized_hash'] = digest({k: v for k, v in replacement.items() if k != 'normalized_hash'})
    for rows in lists:
        for index, row in enumerate(rows):
            if row['normalized_hash'] == old_ref:
                rows[index] = deepcopy(replacement)
    observation['ref_id'] = replacement['normalized_hash']
    observation['observation'].update({k: v for k, v in changes.items() if k in observation['observation']})
    return replacement


@pytest.mark.parametrize('ticker,expected', [
    ('CORZ', ('296.243백만 USD', '1,494.979백만 USD')),
    ('TSLA', ('14,897백만 USD', '13,014백만 USD')),
    ('WULF', ('-178.948백만 USD', '2,230.788백만 USD')),
])
def test_retained_amounts_add_only_same_filing_counterpart_and_label_provenance(ticker, expected):
    case = _case(ticker)
    before = digest(case)
    cfo = _observation(case, 'operating_cashflow')
    capex = _observation(case, 'ppe_capex_cash_outflow')
    refs = [cfo['ref_id']]
    legacy = _display(case, refs, include_paired=False)
    assert legacy[0]['source_refs'] == (cfo['ref_id'],)
    assert legacy[0]['formatting'] == CONTRACT
    rows = _display(case, refs)
    assert len(rows) == 1
    row = rows[0]
    assert row['formatting'] == PAIRED_CONTRACT
    assert row['source_refs'] == (cfo['ref_id'], capex['ref_id'])
    assert '모델 인용: 영업현금흐름 ' + expected[0] in row['text']
    assert '같은 공시 보완: 유형자산 취득 현금지출 ' + expected[1] in row['text']
    assert '2026-01-01~2026-09-30 누적 · SEC 회사 전체' in row['text']
    assert cfo['observation']['source_document_id'] in row['text']
    assert row['numeric_keys'] == tuple(ref + ':fields.value' for ref in row['source_refs'])
    assert 'FCF' not in row['text'] and '잉여현금흐름' not in row['text']
    assert refs == [cfo['ref_id']] and digest(case) == before


def test_two_cited_amounts_keep_existing_rows_without_supplemental_label_or_duplicate():
    case = _case()
    refs = [_observation(case, metric)['ref_id'] for metric in
            ('operating_cashflow', 'ppe_capex_cash_outflow')]
    assert _display(case, refs) == _display(case, refs, include_paired=False)


def test_capex_anchor_can_display_existing_cashflow_without_reclassifying_citations():
    case = _case()
    capex = _observation(case, 'ppe_capex_cash_outflow')['ref_id']
    row = _display(case, [capex])[0]
    assert '모델 인용: 유형자산 취득 현금지출 1,494.979백만 USD' in row['text']
    assert '같은 공시 보완: 영업현금흐름 296.243백만 USD' in row['text']


def test_no_cited_cashflow_operand_never_adds_a_pair():
    case = _case('IBM')
    assert _display(case, []) == []
    refs = [_observation(case, 'dividends')['ref_id']]
    assert _display(case, refs) == _display(case, refs, include_paired=False)


@pytest.mark.parametrize('changes', [
    {'source_document_id': 'different-accession'},
    {'filing_date': '2026-11-06'},
    {'period_start': '2026-07-01', 'period_role': 'reported_quarter_duration'},
    {'current_prior_role': 'prior'},
    {'statement_basis': 'consolidated'},
    {'currency': 'KRW', 'unit': 'KRW'},
    {'canonical_company_id': 'another-company'},
    {'canonical_security_id': 'another-security'},
])
def test_different_identity_period_scope_or_currency_does_not_create_comparable_pair(changes):
    case = _case()
    anchor = _observation(case, 'operating_cashflow')['ref_id']
    _replace_record(case, 'ppe_capex_cash_outflow', **changes)
    assert _display(case, [anchor]) == _display(case, [anchor], include_paired=False)


def test_two_candidate_operands_are_ambiguous_even_when_one_has_invalid_value_copy():
    case = _case()
    anchor = _observation(case, 'operating_cashflow')['ref_id']
    extra = deepcopy(_observation(case, 'ppe_capex_cash_outflow'))
    extra['ref_id'] = 'unbound-second-observation'
    extra['observation']['value'] += 1
    case['context']['economic_context']['observations'].append(extra)
    assert _display(case, [anchor]) == _display(case, [anchor], include_paired=False)


@pytest.mark.parametrize('failure', ['source_missing', 'value_disagrees', 'duplicate_context_disagrees'])
def test_unavailable_or_inconsistent_operand_is_not_filled_or_silently_chosen(failure):
    case = _case()
    anchor = _observation(case, 'operating_cashflow')['ref_id']
    target = _observation(case, 'ppe_capex_cash_outflow')
    if failure == 'source_missing':
        for rows in (case['source']['projection']['fields'],
                     case['source']['packet']['stocks'][0]['reported_absolute_context_fields']):
            rows[:] = [row for row in rows if row['normalized_hash'] != target['ref_id']]
    elif failure == 'value_disagrees':
        target['observation']['value'] += 1
    else:
        extra = deepcopy(target)
        extra['observation']['value'] += 1
        case['context']['economic_context']['observations'].append(extra)
    rows = _display(case, [anchor])
    assert rows == _display(case, [anchor], include_paired=False)
    assert '보완' not in rows[0]['text']

