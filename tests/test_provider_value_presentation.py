"""Offline provider-valued display/diagnostics; no new selection authority."""
from copy import deepcopy
import socket
import sqlite3

import pytest

from app.services import economic_entry_review as entry
from app.services import economic_review_context as economic
from app.services import regular_summary_compact as summary


EARNINGS = 'REPORTED_EPS_MULTIPLE'
BOOK = 'BOOK_VALUE_MULTIPLE'
FY1 = 'FY1_EPS_MULTIPLE'


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('provider presentation tests forbid external work')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def quote_case(kind='REPORTED_EPS', *, provider=True):
    subject = dict(ticker='SYN', security_id='NYSE:SYN', issuer_id='42',
                   currency='USD', assessment_date='2026-12-14',
                   completed_session='2026-12-11', source_generation='offline')
    denominator = dict(subject=deepcopy(subject), ref_id='owned-denominator', kind=kind,
                       origin='PROVIDER_REPORTED_VALUE' if provider else 'REPORTED_VALUE',
                       value=5.0, observed_on='2026-12-14', period='PROVIDER_TTM')
    if provider:
        denominator['source_context'] = dict(provider='finnhub', period_basis='PROVIDER_TTM',
            scenario_use='CONDITIONAL_REVIEW', comparison_eligible=True)
    quote = dict(subject=deepcopy(subject), observed_on='2026-12-11',
                 status='QUALIFIED_COMPLETED_CLOSE', value=80.0)
    chart = dict(value=80.0, session='2026-12-11', currency='USD')
    return subject, denominator, quote, chart


@pytest.mark.parametrize('kind', ['REPORTED_EPS', 'BPS'])
def test_explicit_provider_comparison_scope_adds_only_arithmetic_context(kind):
    subject, denominator, quote, chart = quote_case(kind)
    before = deepcopy((subject, denominator, quote, chart))
    row, = economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart)
    assert row == dict(denominator_ref='owned-denominator', kind=kind,
        quote_state='QUALIFIED_COMPLETED_CLOSE', quote_value=80.0, arithmetic_multiple=16.0,
        chart_relationship='SAME_NUMBER_NOT_BASIS_PROOF', combined_price_authority=False)
    assert (subject, denominator, quote, chart) == before


@pytest.mark.parametrize('comparison', [False, None, 'true', 1])
def test_unproven_provider_basis_never_creates_current_price_arithmetic(comparison):
    subject, denominator, quote, chart = quote_case()
    denominator['source_context']['comparison_eligible'] = comparison
    row, = economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart)
    assert row['quote_state'] == 'UNAVAILABLE'
    assert row['chart_relationship'] == 'UNAVAILABLE'
    assert 'arithmetic_multiple' not in row and row['combined_price_authority'] is False


@pytest.mark.parametrize('source', [None, {}, 'unverified',
    dict(comparison_eligible=True, scenario_use='SENSITIVITY_ONLY'),
    dict(comparison_eligible=True, scenario_use='UNAVAILABLE_NONPOSITIVE')])
def test_provider_origin_requires_positive_owner_scope_even_for_a_known_quote(source):
    subject, denominator, quote, chart = quote_case()
    denominator['source_context'] = source
    row, = economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart)
    assert row['quote_state'] == 'UNAVAILABLE' and 'quote_value' not in row


@pytest.mark.parametrize('kind,origin', [('FY1_EPS', 'REPORTED_ESTIMATE'),
                                        ('BPS', 'DERIVED_VERIFIED_VALUE')])
def test_frozen_denominators_without_source_context_keep_exact_diagnostic_shape(kind, origin):
    subject, denominator, quote, chart = quote_case(kind, provider=False)
    denominator['origin'] = origin
    before = deepcopy(denominator)
    row, = economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart)
    assert row == dict(denominator_ref='owned-denominator', kind=kind,
        quote_state='QUALIFIED_COMPLETED_CLOSE', chart_relationship='SAME_NUMBER_NOT_BASIS_PROOF',
        combined_price_authority=False, quote_value=80.0, arithmetic_multiple=16.0)
    assert denominator == before and 'source_context' not in denominator


@pytest.mark.parametrize('invalid', ['future_observation', 'wrong_subject', 'forecast_origin'])
def test_reported_earnings_does_not_relax_subject_cutoff_or_forward_basis(invalid):
    subject, denominator, quote, chart = quote_case()
    if invalid == 'future_observation':
        denominator['observed_on'] = '2026-12-15'
    elif invalid == 'wrong_subject':
        denominator['subject']['ticker'] = 'OTHER'
    else:
        denominator['origin'] = 'REPORTED_ESTIMATE'
    assert economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart) == []


def test_conflicting_provider_quote_remains_conflicting_and_never_aligned():
    subject, denominator, quote, chart = quote_case()
    quote['status'] = 'CONFLICT'
    row, = economic.quote_diagnostics(subject, [denominator], {denominator['ref_id']: quote}, chart)
    assert row['quote_state'] == 'CONFLICT' and row['chart_relationship'] == 'UNAVAILABLE'
    assert 'arithmetic_multiple' not in row


def selected(method, basis='BUSINESS_JUDGMENT'):
    source = dict(provider='finnhub', period_basis='PROVIDER_TTM',
                  scenario_use='CONDITIONAL_REVIEW', comparison_eligible=True)
    denominator = dict(ref_id='owned-denominator', value=5.0,
                       origin='PROVIDER_REPORTED_VALUE', source_context=source)
    scenarios = {key: dict(unit='MULTIPLE_X', value=value)
                 for key, value in zip(('low', 'base', 'high'), (8.0, 10.0, 12.0), strict=True)}
    candidate = dict(candidate_id='candidate', status='MODEL_METHOD_REVIEW_REQUIRED',
                     method_id=method, denominator=denominator,
                     assumptions=dict(basis=basis, kind='MODEL_ASSUMPTION', scenarios=scenarios))
    return dict(state='VALUE_RANGE_ONLY', candidate_id='candidate', candidate=candidate,
                production_authorized=True, action_authority=False)


@pytest.mark.parametrize('method', [FY1, BOOK, EARNINGS])
def test_business_judgment_multiples_never_become_payout_or_roe_arithmetic(method):
    value = selected(method)
    before = deepcopy(value)
    assert economic.assumption_diagnostics(value['candidate'], {}) is None
    assert entry.reinvestment_assumption_review(value) is None
    assert entry._base_registered_diagnostics(value) is None
    assert value == before


def test_reported_earnings_has_no_new_steady_state_mechanism():
    value = selected(EARNINGS, 'ECONOMIC_MECHANISM')
    value['candidate']['assumptions']['scenarios'] = {
        key: dict(unit='DECIMAL_FRACTION', required_return=0.12,
                  sustainable_growth=0.02, payout_fraction=0.5)
        for key in ('low', 'base', 'high')}
    assert economic.assumption_diagnostics(value['candidate'], {}) is None
    assert entry.reinvestment_assumption_review(value) is None


def test_provider_comparison_restriction_also_blocks_reverse_quote_diagnostics():
    value = selected(BOOK, 'ECONOMIC_MECHANISM')
    candidate = value['candidate']
    candidate['denominator']['source_context']['comparison_eligible'] = False
    candidate['assumptions']['scenarios']['base'] = dict(unit='DECIMAL_FRACTION',
        required_return=0.12, sustainable_growth=0.02, sustainable_roe=0.14)
    row = economic.assumption_diagnostics(candidate, dict(denominator_ref='owned-denominator',
        quote_state='QUALIFIED_COMPLETED_CLOSE', quote_value=80.0))
    assert row['price_target_authority'] is False
    assert 'implied_parameter' not in row and 'implied_value' not in row


def test_independent_preferred_boundary_does_not_grant_unproven_chart_comparison():
    value = selected(EARNINGS)
    value['state'] = 'CONDITIONAL_PREFERRED'
    value['candidate']['denominator']['source_context']['comparison_eligible'] = False
    assert entry.conditional_price_overlap({}, value, existing_owner_basis_verified=True) == dict(
        state='ECONOMIC_PRICE_COMPARISON_UNAVAILABLE', action_authority=False)


def test_new_method_is_visible_in_every_summary_audit_surface():
    row = dict(economic_method=dict(method_review_audit=[dict(method_id=EARNINGS,
        state='INSUFFICIENT_EVIDENCE', rationale='보고 이익의 반복 가능성을 확인한다.',
        evidence_refs=['owned-business'])]))
    before = deepcopy(row)
    for text in (summary._method_line(row), '\n'.join(summary._method_reviews(row)),
                 '\n'.join(summary._independent_method_lines(row)), '\n'.join(summary._methods_v7(row))):
        assert '보고 이익법' in text and '장부가법' not in text
    assert row == before


@pytest.mark.parametrize('basis,origin,expected', [
    ('PROVIDER_TTM', 'PROVIDER_REPORTED_VALUE', '공급자 TTM 이익법'),
    ('ANNUAL', 'REPORTED_VALUE', '보고 연간 이익법'),
    ('TTM', 'DERIVED_VERIFIED_VALUE', '보고 TTM 이익법'),
    ('PROVIDER_PERIOD_UNSPECIFIED', 'PROVIDER_REPORTED_VALUE', '공급자 기간 미상 이익법'),
])
def test_selected_reported_earnings_period_comes_from_explicit_owned_metadata(basis, origin, expected):
    method = selected(EARNINGS)
    method['candidate']['denominator']['origin'] = origin
    method['candidate']['denominator']['source_context']['period_basis'] = basis
    method['method_review_audit'] = [dict(method_id=EARNINGS, state='PROPOSAL_COMPILED')]
    lines = summary._independent_method_lines(dict(economic_method=method))
    assert len(lines) == 1 and expected in lines[0]
    assert '공시 BPS' not in lines[0] and 'FY1' not in lines[0]


@pytest.mark.parametrize('basis,expected', [
    ('PROVIDER_QUARTERLY', '공급자 분기 장부가법'),
    ('PROVIDER_PERIOD_UNSPECIFIED', '공급자 기간 미상 장부가법'),
])
def test_selected_provider_book_value_never_claims_official_filing_origin(basis, expected):
    method = selected(BOOK)
    method['candidate']['denominator']['source_context']['period_basis'] = basis
    method['method_review_audit'] = [dict(method_id=BOOK, state='PROPOSAL_COMPILED')]
    text = '\n'.join(summary._independent_method_lines(dict(economic_method=method)))
    assert expected in text and '공시' not in text


def test_unselected_reported_review_does_not_guess_a_ttm_or_annual_period():
    method = dict(method_review_audit=[dict(method_id=EARNINGS, state='SOURCE_UNAVAILABLE')])
    text = '\n'.join(summary._independent_method_lines(dict(economic_method=method)))
    assert text == '독립 보고 이익법 · 보고 EPS 미확보'
    assert all(label not in text for label in ('TTM', '연간', 'FY1', '공시 BPS'))


def test_old_audit_wording_is_exact_and_new_coverage_does_not_claim_official_only():
    method = dict(method_review_audit=[dict(method_id=FY1, state='SOURCE_UNAVAILABLE'),
                                      dict(method_id=BOOK, state='SOURCE_UNAVAILABLE')])
    row = dict(economic_method=method)
    assert summary._method_line(row, method_coverage=True) == (
        'FY1 이익법: 적격 FY1 EPS 미확보 · 장부가법: 적격 공시 BPS 미확보')
    assert summary._independent_method_lines(row) == [
        '독립 FY1 이익법 · 적격 FY1 EPS 미확보', '독립 장부가법 · 적격 공시 BPS 미확보']
    assert summary._methods_v7(row) == [
        '독립 방법 · FY1 이익법 적격 EPS 미확보 / 장부가법 적격 BPS 미확보']
    method['method_review_audit'].append(dict(method_id=EARNINGS, state='SOURCE_UNAVAILABLE'))
    assert summary._independent_method_lines(row)[1] == '독립 장부가법 · BPS 미확보'
