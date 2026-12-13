"""P3-01 is report-only and never grants a new arithmetic or valuation role."""

from copy import deepcopy

import pytest

from app.services.investor_report import verify_report_bundle, write_report_bundle
from app.services.investor_report_data import build_report_document, project_financial_pairs
from app.services.investor_report_integration import attach_stock_report_context
from tests.test_investor_report_data import _stock


def _input(metric, *, unit='USD'):
    facts, periods = [], {}
    for side, role, year, value in (('current', 'current', 2026, -2302000000),
                                   ('prior', 'comparative', 2025, -503000000)):
        periods[side] = dict(period_start=f'{year}-01-01', period_end=f'{year}-09-30',
                             period_role='year_to_date_cumulative')
        facts.append(dict(ref_id=f'{metric}:{side}', kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',
            observation=dict(metric=metric, unit=unit, currency=unit, statement_basis='CFS',
                source_provider='sec_edgar' if unit == 'USD' else 'dart',
                source_document_id='same-filing', current_prior_role=role, **periods[side], value=value)))
    return dict(economic_context=dict(observations=facts, relationships=[dict(
        kind='REPORTED_DURATION_COMPARISON_CONTEXT_ONLY', basis='SAME_FILING_SAME_REPORTED_PERIOD', metric=metric,
        unit=unit, source_refs=[row['ref_id'] for row in facts], current_value=facts[0]['observation']['value'],
        prior_value=facts[1]['observation']['value'], **periods)]))


@pytest.mark.parametrize('metric,display_key', (
    ('operating_cashflow', 'operating_cash_flow'), ('gross_profit', 'gross_profit'),
    ('selling_general_administrative_expense', 'selling_general_administrative_expense'),
    ('net_income', 'net_income'), ('owners_parent_net_income', 'owners_parent_net_income'),
))
def test_display_preserves_reported_periods_and_signed_values(metric, display_key):
    source = _input(metric)
    before = deepcopy(source)
    row, = project_financial_pairs(source)
    assert row['metric'] == display_key
    assert row['current']['value'] == -2302000000 and row['previous']['value'] == -503000000
    assert row['current']['period']['start'] == '2026-01-01' and row['previous']['period']['end'] == '2025-09-30'
    assert row['source_refs'] == [f'{metric}:current', f'{metric}:prior']
    assert row['change_pct'] is None and row['scope'] == 'REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION'
    assert source == before


def test_existing_korean_cfo_does_not_require_an_sec_duration_proof():
    source = _input('operating_cash_flow', unit='KRW')
    source['economic_context'].pop('relationships')
    row, = project_financial_pairs(source)
    assert row['metric'] == 'operating_cash_flow' and row['label'] == '영업현금흐름'
    assert row['unit'] == 'KRW' and row['display_unit'] == '억원'
    assert row['provider'] == 'dart' and row['change_pct'] is None


def test_two_cfo_spellings_are_equivalent_only_with_matching_duration_proof():
    source = _input('operating_cashflow')
    source['economic_context']['observations'][1]['observation']['metric'] = 'operating_cash_flow'
    row, = project_financial_pairs(source)
    assert row['metric'] == 'operating_cash_flow'
    source['economic_context'].pop('relationships')
    assert project_financial_pairs(source) == []


@pytest.mark.parametrize('key,value', (
    ('source_document_id', 'other-filing'), ('unit', 'KRW'), ('currency', 'KRW'),
    ('statement_basis', 'OFS'), ('profit_scope', 'PARENT'), ('period_role', 'reported_quarter_duration'),
    ('period_start', '2025-07-01'), ('source_provider', 'other-provider'), ('value', 42), ('raw_artifact_sha256', 'other-raw'),
))
def test_scope_or_lineage_mismatch_fails_closed(key, value):
    source = _input('net_income')
    source['economic_context']['observations'][1]['observation'][key] = value
    assert project_financial_pairs(source) == []


@pytest.mark.parametrize('defect', ('duplicate', 'duplicate_observation', 'wrong_refs', 'wrong_basis', 'missing_proof'))
def test_ambiguous_or_unbound_comparisons_are_omitted(defect):
    source = _input('gross_profit')
    econ = source['economic_context']
    proof = econ['relationships'][0]
    if defect == 'duplicate':
        econ['relationships'].append(deepcopy(proof))
    elif defect == 'duplicate_observation':
        alternate = deepcopy(econ['observations'][0])
        alternate['ref_id'] = 'ambiguous-current'
        econ['observations'].append(alternate)
    elif defect == 'wrong_refs':
        proof['source_refs'].reverse()
    elif defect == 'wrong_basis':
        proof['basis'] = 'OTHER_FILING'
    else:
        econ['relationships'].clear()
    assert project_financial_pairs(source) == []


def test_total_and_parent_attributable_income_are_not_interchangeable():
    total, parent = (_input(metric)['economic_context'] for metric in ('net_income', 'owners_parent_net_income'))
    combined = {key: total[key] + parent[key] for key in total}
    rows = project_financial_pairs({'economic_context': combined})
    assert [row['metric'] for row in rows] == ['net_income', 'owners_parent_net_income']
    assert rows[0]['label'] != rows[1]['label'] and rows[0]['source_refs'] != rows[1]['source_refs']


@pytest.mark.parametrize('kind', ('regular', 'research', 'preopen'))
def test_report_storage_and_html_preserve_pairs_and_original_text(kind, tmp_path):
    messages = [_stock(chart='us')]
    message = messages[0]
    message['report_row'] = message.pop('summary_row')
    message['report_detail'] = {}
    context = dict(kind=kind, market='us', financial_contexts={'A': {'core_input': _input('net_income')}})
    attach_stock_report_context(messages, context)
    pairs = message['report_financial_pairs']
    original = deepcopy(messages)
    if kind == 'preopen':
        context['regular_messages'] = original
        context['opening_session'] = '2026-12-14'
        messages = [{'message_id': 'A', 'text': '장전 원문', 'NO_SEND': True}]
    receipt = write_report_bundle(tmp_path, messages, report_context=context)
    assert verify_report_bundle(tmp_path, receipt, messages) == receipt
    document = build_report_document(messages, report_context=context)
    assert document['stocks'][0]['financial_pairs'] == pairs
    assert pairs[0]['metric'] == 'net_income'
    html = (tmp_path / receipt['files']['html']['path']).read_text()
    assert '전체 순이익' in html
    assert original[0]['text'] == '원래 수락본 <raw> 0.003586'
    assert message == original[0]
