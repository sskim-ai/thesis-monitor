from copy import deepcopy
from datetime import date

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.services.valuation_method_scenarios import (
    BOOK, FY1, Denominator, Evidence, MarketPrice, Proposal, Selection, Subject,
    accept_method_selection, compile_method_catalog, method_registry, price_comparison, proposal_schema, selection_schema,
)
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema, scan_provider_structured_output_schema


@pytest.fixture
def subject():
    return Subject(ticker='TEST', security_id='NYSE:TEST', issuer_id='ISSUER:42', share_class='COMMON',
                   share_basis='CURRENT_TRADED_COMMON_SHARE', currency='USD', assessment_date=date(2026, 12, 3),
                   completed_session=date(2026, 12, 2), source_generation='sealed-run')


def denominator(subject, method):
    return Denominator(subject=subject, ref_id='owner-per-share-' + method,
                       kind='FY1_EPS' if method == FY1 else 'BPS',
                       origin='REPORTED_ESTIMATE' if method == FY1 else 'DERIVED_VERIFIED_VALUE',
                       value=12.0 if method == FY1 else 40.0, unit='CURRENCY_PER_CURRENT_TRADED_SHARE',
                       period='2027.06E' if method == FY1 else '2026-09-30',
                       observed_on=date(2026, 11, 10), owner_receipt_sha256='a' * 64, evidence_refs=('filing-ref',))


def evidence(subject, role, ref, **extras):
    return Evidence(subject=subject, ref_id=ref, as_of=date(2026, 11, 10), role=role,
                    owner_receipt_sha256='b' * 64, **extras)


def proposal(denom, method, *, basis='ECONOMIC_MECHANISM', **edits):
    if basis == 'ECONOMIC_MECHANISM':
        cases = [dict(unit='DECIMAL_FRACTION', required_return=0.12, sustainable_growth=0.02,
                      **({'payout_fraction': payout} if method == FY1 else {'sustainable_roe': payout}))
                 for payout in ((0.4, 0.5, 0.6) if method == FY1 else (0.10, 0.12, 0.14))]
    else:
        cases = [dict(unit='MULTIPLE_X', value=value) for value in (5.0, 7.0, 9.0)]
    fields = dict(method_id=method, denominator_ref=denom.ref_id, period=denom.period, basis=basis,
                  scenarios=dict(zip(('low', 'base', 'high'), cases, strict=True)), basis_refs=[],
                  driver_refs=['owned-driver'], counterevidence_refs=['owned-risk'],
                  rationale='Expected reinvestment and uncertainty are explicit inputs.',
                  invalidators=['The supporting moat erodes.'])
    return Proposal.model_validate(fields | edits)


def fixture_inputs(subject, method=FY1, *, basis='ECONOMIC_MECHANISM'):
    denom = denominator(subject, method)
    return dict(subject=subject, proposals=[proposal(denom, method, basis=basis)], denominators=[denom],
                evidence=[evidence(subject, 'BUSINESS_DRIVER', 'owned-driver'),
                          evidence(subject, 'COUNTEREVIDENCE', 'owned-risk')])


def choose(state, candidate_id, *, boundary=None):
    return Selection(state=state, candidate_id=candidate_id, boundary=boundary,
                     rationale='Uncertainty remains around the earnings path.',
                     counterevidence_refs=('owned-risk',) if candidate_id else ())


@pytest.mark.parametrize(('method', 'prices'), [
    (FY1, {'low': 48.0, 'base': 60.0, 'high': 72.0}), (BOOK, {'low': 32.0, 'base': 40.0, 'high': 48.0}),
])
def test_independent_method_can_be_computed_despite_history_or_price_conflict(subject, method, prices):
    inputs = fixture_inputs(subject, method)
    registry = method_registry(subject, inputs['denominators'], history_status={'PER': 'MISSING', 'PBR': 'MISSING'})
    assert next(row for row in registry if row['method_id'] == method)['state'] == 'PROPOSAL_REVIEW_REQUIRED'
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    assert candidate['calculation']['prices'] == prices
    assert candidate['denominator']['period'] == inputs['denominators'][0].period
    assert candidate['denominator']['value_kind'] == ('FACT' if method == FY1 else 'DERIVED')
    assert candidate['assumptions']['kind'] == 'MODEL_ASSUMPTION'
    quote = MarketPrice(subject=subject, observed_on=subject.assessment_date, status='CONFLICT', value=None,
                        owner_receipt_sha256='c' * 64)
    accepted = accept_method_selection(choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='low'),
                                       catalog, expected_catalog_sha256=catalog['catalog_sha256'],
                                       current_price=quote, **inputs)
    assert accepted['preferred_value'] == prices['low'] and accepted['production_authorized'] is False
    assert accepted['comparison'] == dict(state='CURRENT_PRICE_COMPARISON_UNAVAILABLE', relation=None,
                                          entry_condition_met=None)
    range_only = accept_method_selection(choose('VALUE_RANGE_ONLY', candidate['candidate_id']), catalog,
                                         expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    assert range_only['prices'] == prices and range_only['preferred_value'] is None


def test_sensitivity_and_rejected_method_never_supply_a_preferred_boundary(subject):
    inputs = fixture_inputs(subject, basis='ARBITRARY_SENSITIVITY')
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    assert candidate['status'] == 'SENSITIVITY_ONLY'
    denied = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='base')
    assert not Draft202012Validator(selection_schema(catalog)).is_valid(denied.model_dump(mode='json'))
    with pytest.raises(ValueError, match='authority_denied'):
        accept_method_selection(denied, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    result = accept_method_selection(choose('METHOD_REJECTED', None), catalog,
                                     expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    assert result['prices'] is None and result['preferred_value'] is None


def test_wire_and_replay_check_b2_ids_instead_of_numbers(subject):
    inputs = fixture_inputs(subject)
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    selected = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='low')
    schema = selection_schema(catalog)
    assert Draft202012Validator(schema).is_valid(selected.model_dump(mode='json'))
    assert not Draft202012Validator(schema).is_valid(selected.model_dump(mode='json') | {'preferred_price': 34.0})
    wire, _ = project_provider_wire_schema({'type': 'object', 'properties': {'review': schema},
                                            'required': ['review'], 'additionalProperties': False})
    assert scan_provider_structured_output_schema(wire)['status'] == 'PASS'
    altered = deepcopy(catalog)
    altered['candidates'][0]['calculation']['prices']['low'] += 1
    with pytest.raises(ValueError, match='catalog_changed'):
        accept_method_selection(selected, altered, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    denied = selected.model_copy(update={'candidate_id': 'another-security'})
    with pytest.raises(ValueError, match='id_not_owned'):
        accept_method_selection(denied, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)


def test_b_wire_only_offers_owned_denominator_and_fiscal_period(subject):
    inputs = fixture_inputs(subject)
    schema = proposal_schema(subject, inputs['denominators'])
    draft = inputs['proposals'][0].model_dump(mode='json')
    assert Draft202012Validator(schema).is_valid([draft])
    assert not Draft202012Validator(schema).is_valid([draft | {'period': '2027.12E'}])
    assert not Draft202012Validator(schema).is_valid([draft | {'denominator_ref': 'another-listing'}])
    wire, _ = project_provider_wire_schema({'type': 'object', 'properties': {'proposals': schema},
                                            'required': ['proposals'], 'additionalProperties': False})
    assert scan_provider_structured_output_schema(wire)['status'] == 'PASS'


def test_current_comparison_uses_completed_trading_session_not_assessment_day(subject):
    candidate, = compile_method_catalog(**fixture_inputs(subject))['candidates']
    quote = MarketPrice(subject=subject, observed_on=subject.completed_session, status='QUALIFIED_COMPLETED_CLOSE',
                        value=50.0, owner_receipt_sha256='c' * 64)
    assert price_comparison(candidate, subject, quote)['relation'] == 'INSIDE'
    assert price_comparison(candidate, subject, quote.model_copy(update={'observed_on': subject.assessment_date})) == {
        'state': 'CURRENT_PRICE_COMPARISON_UNAVAILABLE', 'relation': None, 'entry_condition_met': None}


@pytest.mark.parametrize(('edit', 'reason'), [
    ({'value': 0.0}, 'NONPOSITIVE_METHOD_DENOMINATOR'),
    ({'observed_on': date(2026, 12, 4)}, 'DENOMINATOR_AVAILABLE_AFTER_CUTOFF'),
    ({'period': '2027.12E'}, 'valuation_method_period_mismatch'),
])
def test_method_input_denials_do_not_gate_other_valuation_methods(subject, edit, reason):
    inputs = fixture_inputs(subject)
    book_owner = denominator(subject, BOOK)
    inputs['proposals'].append(proposal(book_owner, BOOK))
    inputs['denominators'] = [inputs['denominators'][0].model_copy(update=edit), book_owner]
    output = compile_method_catalog(**inputs)
    assert [row['method_id'] for row in output['candidates']] == [BOOK]
    assert output['excluded'] == [dict(method_id=FY1, state='UNAVAILABLE', reason=reason)]


@pytest.mark.parametrize('change', [
    {'currency': 'KRW'}, {'security_id': 'NYSE:OTHER'}, {'issuer_id': 'ISSUER:7'},
    {'share_class': 'PREFERRED'}, {'share_basis': 'CURRENT_TRADED_DEPOSITARY_SHARE'},
])
def test_other_security_or_currency_cannot_supply_denominator(subject, change):
    inputs = fixture_inputs(subject)
    source = inputs['denominators'][0]
    inputs['denominators'] = [source.model_copy(update={'subject': subject.model_copy(update=change)})]
    result = compile_method_catalog(**inputs)
    assert result['candidates'] == []
    assert result['excluded'][0]['reason'] == 'ISSUER_SECURITY_CURRENCY_OR_SHARE_BASIS_MISMATCH'


def test_overflow_pct_confusion_and_out_of_order_cases_are_rejected(subject):
    inputs = fixture_inputs(subject, basis='ARBITRARY_SENSITIVITY')
    denom = inputs['denominators'][0]
    inputs['denominators'] = [denom.model_copy(update={'value': 1e308})]
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_scenario_arithmetic_unrepresentable'
    inputs = fixture_inputs(subject)
    data = inputs['proposals'][0].model_dump(mode='json')
    data['scenarios']['low']['required_return'] = 12.0
    with pytest.raises(ValidationError):
        Proposal.model_validate(data)
    data['scenarios']['low']['required_return'] = 0.0201
    inputs['proposals'] = [Proposal.model_validate(data)]
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_scenario_order_mismatch'
    data['scenarios']['low']['required_return'] = 0.02
    inputs['proposals'] = [Proposal.model_validate(data)]
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_economic_assumptions_incompatible'


def test_no_price_range_from_unowned_or_only_disjoint_peer_evidence(subject):
    inputs = fixture_inputs(subject, basis='COMPARABLE_MULTIPLES')
    denom = inputs['denominators'][0]
    inputs['proposals'] = [proposal(denom, FY1, basis='COMPARABLE_MULTIPLES', basis_refs=('peer-a', 'peer-b'))]
    inputs['evidence'] += [evidence(subject, 'COMPARABLE_PE', 'peer-a', multiple_low=5.0, multiple_high=6.0),
                           evidence(subject, 'COMPARABLE_PE', 'peer-b', multiple_low=8.0, multiple_high=10.0)]
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_multiple_outside_source_range'
    inputs['evidence'].pop()
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_method_evidence_not_owned'
