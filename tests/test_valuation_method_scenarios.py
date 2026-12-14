from copy import deepcopy
from datetime import date

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.services.valuation_method_scenarios import (
    BOOK, EARNINGS, FY1, Denominator, Evidence, MarketPrice, Proposal, Selection, Subject,
    accept_method_selection, compile_method_catalog, method_registry, price_comparison, proposal_schema, selection_schema,
)
from app.services.unified_snapshot_contract import digest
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


def provider_inputs(subject, *, method=EARNINGS, period_basis='PROVIDER_TTM',
                    scenario_use='CONDITIONAL_REVIEW', comparison_eligible=True,
                    basis='BUSINESS_JUDGMENT'):
    source = denominator(subject, FY1 if method == EARNINGS else method)
    context = dict(provider='finnhub', field='epsTTM' if method == EARNINGS else 'bookValuePerShareQuarterly',
                   period_basis=period_basis, period_end=None, observed_on='2026-11-10',
                   observed_on_basis='PROVIDER_RETRIEVAL_DATE', scenario_use=scenario_use,
                   comparison_eligible=comparison_eligible,
                   limitation_codes=['EXACT_FISCAL_PERIOD_END_NOT_PROVIDED'])
    source = source.model_copy(update=dict(ref_id='provider-per-share-' + method,
        kind='REPORTED_EPS' if method == EARNINGS else 'BPS', origin='PROVIDER_REPORTED_VALUE',
        period=period_basis, source_context=context))
    rationales = dict(low='Margin pressure reduces the multiple warranted by the business.',
                      base='Established operating profitability supports the central assumption.',
                      high='Improved operating durability supports the upper conditional assumption.')
    draft = proposal(source, method, basis=basis,
                     **({'boundary_rationales': rationales} if basis == 'BUSINESS_JUDGMENT' else {}))
    return dict(subject=subject, proposals=[draft], denominators=[source],
                evidence=[evidence(subject, 'BUSINESS_DRIVER', 'owned-driver'),
                          evidence(subject, 'COUNTEREVIDENCE', 'owned-risk')],
                include_reported_eps=True)


@pytest.mark.parametrize(('method', 'expected'), [
    (FY1, dict(denominator='fe00df82e566820d073d059794b5a9b4fdfb473fc27680ec9deea89862b6d3f2',
               registry='22d702d6854bdf21983712ece1a52680948eecd8d80074b7a51385d372360a6e',
               schema='81caa64f4ff3de5fc3836849976e4142cffc8f86eec1e8288e4bc85e1b464414',
               catalog='32c78a1a1b85f013175a70cea1191495d813ff00f7b650da1f9d4059374327d3',
               selection='fc1e835b41cc82ffa912a1b3e9d25786d72a81b1ceb837e48b4246d590c300bd')),
    (BOOK, dict(denominator='d2e1d8fc6ecbd09a0cc021859d387994145aff7c574daccfc03af9afda1c7994',
                registry='32dbab5ad8e0267c32292238e9aeea82d8cb7d43a6dab1ca66a1619ebf3e15b3',
                schema='878f0ddf4ac0106d4341beec26d783e28552fff31e85db7e53cea810964cffe9',
                catalog='4cee04148926466df4366b33a072a0b053739228ec2ce4280d14965e6c78cca3',
                selection='5a9410df71db8509dfbcf4e098e5c6662d1d981a8b6b814f3e7a0597341ba1c1')),
])
def test_legacy_sealed_contract_bytes_remain_unchanged(subject, method, expected):
    # Captured from the unmodified Mac snapshot before introducing the opt-in policy.
    inputs = fixture_inputs(subject, method)
    catalog = compile_method_catalog(**inputs)
    assert 'source_context' not in inputs['denominators'][0].model_dump(mode='json')
    assert 'boundary_rationales' not in inputs['proposals'][0].model_dump(mode='json')
    actual = dict(denominator=digest(inputs['denominators'][0].model_dump(mode='json')),
                  registry=digest(method_registry(subject, inputs['denominators'], history_status={})),
                  schema=digest(proposal_schema(subject, inputs['denominators'])),
                  catalog=catalog['catalog_sha256'], selection=digest(selection_schema(catalog)))
    assert actual == expected


@pytest.mark.parametrize(('method', 'period_basis', 'prices'), [
    (EARNINGS, 'PROVIDER_TTM', {'low': 60.0, 'base': 84.0, 'high': 108.0}),
    (EARNINGS, 'TTM', {'low': 60.0, 'base': 84.0, 'high': 108.0}),
    (EARNINGS, 'ANNUAL', {'low': 60.0, 'base': 84.0, 'high': 108.0}),
    (EARNINGS, 'PROVIDER_ANNUAL', {'low': 60.0, 'base': 84.0, 'high': 108.0}),
    (BOOK, 'PROVIDER_QUARTERLY', {'low': 200.0, 'base': 280.0, 'high': 360.0}),
])
def test_provider_denominator_supports_grounded_scenarios_without_official_reclassification(
        subject, method, period_basis, prices):
    inputs = provider_inputs(subject, method=method, period_basis=period_basis)
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    assert candidate['status'] == 'MODEL_METHOD_REVIEW_REQUIRED'
    assert candidate['calculation']['prices'] == prices
    source = candidate['denominator']
    assert source['origin'] == 'PROVIDER_REPORTED_VALUE'
    assert source['source_context'] == inputs['denominators'][0].source_context
    assert source['source_context']['period_end'] is None
    assert source['value'] == inputs['denominators'][0].value
    assert candidate['assumptions']['kind'] == 'MODEL_ASSUMPTION'
    assert set(candidate['assumptions']['boundary_rationales']) == {'low', 'base', 'high'}
    assert 'FY1' not in candidate['calculation']['formula']
    selected = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='base')
    accepted = accept_method_selection(selected, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    assert accepted['preferred_value'] == prices['base']
    assert accepted['production_authorized'] is False


def test_quote_basis_limitation_does_not_block_independent_value_review(subject):
    inputs = provider_inputs(subject, comparison_eligible=False)
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    assert candidate['status'] == 'MODEL_METHOD_REVIEW_REQUIRED'
    quote = MarketPrice(subject=subject, observed_on=subject.completed_session,
                        status='QUALIFIED_COMPLETED_CLOSE', value=50.0, owner_receipt_sha256='c' * 64)
    selected = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='low')
    assert Draft202012Validator(selection_schema(catalog)).is_valid(selected.model_dump(mode='json'))
    result = accept_method_selection(selected, catalog, expected_catalog_sha256=catalog['catalog_sha256'],
                                     current_price=quote, **inputs)
    assert result['preferred_value'] == 60.0
    assert result['comparison'] == dict(state='CURRENT_PRICE_COMPARISON_UNAVAILABLE', relation=None,
                                      entry_condition_met=None)


@pytest.mark.parametrize('method', [EARNINGS, BOOK])
@pytest.mark.parametrize('scenario_use', ['SENSITIVITY_ONLY', 'CONDITIONAL_REVIEW'])
def test_unspecified_provider_period_cannot_supply_preferred_boundary(subject, method, scenario_use):
    inputs = provider_inputs(subject, method=method, period_basis='PROVIDER_PERIOD_UNSPECIFIED',
                             scenario_use=scenario_use, comparison_eligible=False)
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    assert candidate['status'] == 'SENSITIVITY_ONLY'
    if method == EARNINGS:
        assert candidate['calculation']['formula'] == 'Reported EPS (period unspecified) × sensitivity multiple'
    denied = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='low')
    assert not Draft202012Validator(selection_schema(catalog)).is_valid(denied.model_dump(mode='json'))
    with pytest.raises(ValueError, match='selection_authority_denied'):
        accept_method_selection(denied, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    result = accept_method_selection(choose('SENSITIVITY_ONLY', candidate['candidate_id']), catalog,
        expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    assert result['prices'] == candidate['calculation']['prices']
    assert result['preferred_value'] is None


@pytest.mark.parametrize('period_basis', ['QUARTER', 'QUARTERLY', 'PROVIDER_QUARTERLY'])
def test_quarterly_eps_is_not_annualized_or_used_as_annual_per_denominator(subject, period_basis):
    inputs = provider_inputs(subject, period_basis=period_basis)
    catalog = compile_method_catalog(**inputs)
    assert catalog['candidates'] == []
    assert catalog['excluded'] == [dict(method_id=EARNINGS, state='UNAVAILABLE',
                                       reason='QUARTERLY_EPS_NOT_ANNUAL_PER_DENOMINATOR')]
    schema = proposal_schema(subject, inputs['denominators'], include_reported_eps=True)
    assert schema['maxItems'] == 0


@pytest.mark.parametrize('origin', ['REPORTED_VALUE', 'DERIVED_VERIFIED_VALUE'])
def test_official_reported_eps_can_use_same_opt_in_method_without_provider_relabel(subject, origin):
    inputs = provider_inputs(subject, period_basis='ANNUAL')
    source = inputs['denominators'][0]
    inputs['denominators'] = [source.model_copy(update={'origin': origin,
        'source_context': dict(period_basis='ANNUAL', scenario_use='CONDITIONAL_REVIEW', comparison_eligible=True)})]
    candidate, = compile_method_catalog(**inputs)['candidates']
    assert candidate['denominator']['origin'] == origin
    assert candidate['denominator']['value_kind'] == ('DERIVED' if origin == 'DERIVED_VERIFIED_VALUE' else 'FACT')


def test_reported_eps_and_business_judgment_require_explicit_new_policy(subject):
    inputs = provider_inputs(subject)
    legacy = inputs | {'include_reported_eps': False}
    assert compile_method_catalog(**legacy)['excluded'][0]['reason'] == 'VALUATION_METHOD_POLICY_DISABLED'
    assert EARNINGS not in {row['method_id'] for row in method_registry(subject, inputs['denominators'], history_status={})}
    registry = method_registry(subject, inputs['denominators'], history_status={}, include_reported_eps=True)
    assert next(row for row in registry if row['method_id'] == EARNINGS)['state'] == 'PROPOSAL_REVIEW_REQUIRED'
    old = fixture_inputs(subject, basis='ARBITRARY_SENSITIVITY')
    draft = old['proposals'][0].model_copy(update={'basis': 'BUSINESS_JUDGMENT',
        'boundary_rationales': inputs['proposals'][0].boundary_rationales})
    old['proposals'] = [draft]
    assert compile_method_catalog(**old)['excluded'][0]['reason'] == 'valuation_business_judgment_policy_disabled'
    assert not Draft202012Validator(proposal_schema(subject, old['denominators'])).is_valid([draft.model_dump(mode='json')])
    assert compile_method_catalog(**(old | {'include_reported_eps': True}))['candidates']


@pytest.mark.parametrize('edit', [
    {'driver_refs': ()}, {'counterevidence_refs': ()}, {'invalidators': ()}, {'boundary_rationales': None},
])
def test_business_judgment_requires_owned_drivers_counterevidence_and_each_boundary_reason(subject, edit):
    inputs = provider_inputs(subject)
    inputs['proposals'] = [inputs['proposals'][0].model_copy(update=edit)]
    catalog = compile_method_catalog(**inputs)
    assert catalog['candidates'] == []
    assert 'requires_' in catalog['excluded'][0]['reason']


@pytest.mark.parametrize('boundary', ['low', 'base', 'high'])
def test_blank_boundary_rationale_is_not_an_economic_explanation(subject, boundary):
    inputs = provider_inputs(subject)
    draft = inputs['proposals'][0].model_dump(mode='json')
    draft['boundary_rationales'][boundary] = '   '
    inputs['proposals'] = [Proposal.model_validate(draft)]
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_business_judgment_requires_boundary_rationales'


def test_new_schema_requires_boundary_reasons_and_preserves_wire_contract(subject):
    inputs = provider_inputs(subject)
    schema = proposal_schema(subject, inputs['denominators'], include_reported_eps=True)
    draft = inputs['proposals'][0].model_dump(mode='json')
    assert Draft202012Validator(schema).is_valid([draft])
    assert not Draft202012Validator(schema).is_valid([{key: value for key, value in draft.items() if key != 'boundary_rationales'}])
    assert not Draft202012Validator(schema).is_valid([draft | {'boundary_rationales': None}])
    assert not Draft202012Validator(schema).is_valid([draft | {'period': 'FY1'}])
    wire, _ = project_provider_wire_schema({'type': 'object', 'properties': {'proposals': schema},
                                           'required': ['proposals'], 'additionalProperties': False})
    assert scan_provider_structured_output_schema(wire)['status'] == 'PASS'


def test_reported_eps_does_not_reuse_forward_earnings_growth_model(subject):
    inputs = provider_inputs(subject, basis='ECONOMIC_MECHANISM')
    result = compile_method_catalog(**inputs)
    assert result['candidates'] == []
    assert result['excluded'][0]['reason'] == 'valuation_reported_eps_economic_mechanism_unsupported'
    schema = proposal_schema(subject, inputs['denominators'], include_reported_eps=True)
    assert not Draft202012Validator(schema).is_valid([inputs['proposals'][0].model_dump(mode='json')])


def test_reported_eps_comparables_require_owned_pe_evidence(subject):
    inputs = provider_inputs(subject, basis='COMPARABLE_MULTIPLES')
    inputs['proposals'] = [inputs['proposals'][0].model_copy(update={'basis_refs': ('peer-pe',)})]
    peer = evidence(subject, 'COMPARABLE_PE', 'peer-pe', multiple_low=5.0, multiple_high=9.0)
    inputs['evidence'].append(peer)
    assert compile_method_catalog(**inputs)['candidates'][0]['calculation']['prices']['base'] == 84.0
    inputs['evidence'][-1] = peer.model_copy(update={'role': 'COMPARABLE_PB'})
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == 'valuation_method_evidence_not_owned'


@pytest.mark.parametrize(('edit', 'reason'), [
    ({'origin': 'REPORTED_ESTIMATE'}, 'METHOD_DENOMINATOR_KIND_MISMATCH'),
    ({'kind': 'FY1_EPS'}, 'METHOD_DENOMINATOR_KIND_MISMATCH'),
    ({'value': 0.0}, 'NONPOSITIVE_METHOD_DENOMINATOR'),
    ({'value': -2.0}, 'NONPOSITIVE_METHOD_DENOMINATOR'),
    ({'observed_on': date(2026, 12, 4)}, 'DENOMINATOR_AVAILABLE_AFTER_CUTOFF'),
    ({'source_context': None}, 'PROVIDER_DENOMINATOR_CONTEXT_MISSING'),
])
def test_provider_semantic_rejection_keeps_existing_methods_usable(subject, edit, reason):
    inputs = provider_inputs(subject)
    inputs['denominators'][0] = inputs['denominators'][0].model_copy(update=edit)
    for method in (FY1, BOOK):
        source = denominator(subject, method)
        inputs['denominators'].append(source)
        inputs['proposals'].append(proposal(source, method))
    catalog = compile_method_catalog(**inputs)
    assert {row['method_id'] for row in catalog['candidates']} == {FY1, BOOK}
    assert catalog['excluded'] == [dict(method_id=EARNINGS, state='UNAVAILABLE', reason=reason)]


def test_three_method_family_catalog_preserves_independent_families_and_replay_binding(subject):
    inputs = provider_inputs(subject)
    for method in (FY1, BOOK):
        source = denominator(subject, method)
        inputs['denominators'].append(source)
        inputs['proposals'].append(proposal(source, method))
    catalog = compile_method_catalog(**inputs)
    assert {row['method_id'] for row in catalog['candidates']} == {FY1, BOOK, EARNINGS}
    assert proposal_schema(subject, inputs['denominators'], include_reported_eps=True)['maxItems'] == 3
    candidate = next(row for row in catalog['candidates'] if row['method_id'] == EARNINGS)
    selected = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='base')
    assert accept_method_selection(selected, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)['preferred_value'] == 84.0
    altered = deepcopy(catalog)
    changed = next(row for row in altered['candidates'] if row['method_id'] == EARNINGS)
    changed['denominator']['source_context']['period_end'] = '2026-09-30'
    with pytest.raises(ValueError, match='catalog_changed'):
        accept_method_selection(selected, altered, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)


@pytest.mark.parametrize('field', ['invalidators', 'low', 'base', 'high'])
def test_new_explanation_limit_matches_schema_and_runtime_without_truncation(subject, field):
    inputs = provider_inputs(subject)
    raw = inputs['proposals'][0].model_dump(mode='json')
    raw['invalidators'] = ['가' * 160] * 4
    raw['boundary_rationales'] = {key: '나' * 160 for key in ('low', 'base', 'high')}
    raw['rationale'] = '다' * 320
    schema = proposal_schema(subject, inputs['denominators'], include_reported_eps=True)
    inputs['proposals'] = [Proposal.model_validate(raw)]
    assert Draft202012Validator(schema).is_valid([raw])
    accepted, = compile_method_catalog(**inputs)['candidates']
    assert accepted['invalidators'] == raw['invalidators']
    assert accepted['assumptions']['boundary_rationales'] == raw['boundary_rationales']
    if field == 'invalidators':
        raw['invalidators'][0] += '가'
        expected = 'valuation_method_invalidator_length_exceeded'
    else:
        raw['boundary_rationales'][field] += '나'
        expected = 'valuation_business_judgment_boundary_rationale_length_exceeded'
    inputs['proposals'] = [Proposal.model_validate(raw)]
    before = deepcopy(raw)
    assert not Draft202012Validator(schema).is_valid([raw])
    assert compile_method_catalog(**inputs)['excluded'][0]['reason'] == expected
    assert raw == before


@pytest.mark.parametrize('method', [FY1, BOOK])
def test_new_invalidator_limit_does_not_change_legacy_method_replay(subject, method):
    inputs = fixture_inputs(subject, method)
    draft = inputs['proposals'][0].model_dump(mode='json')
    draft['invalidators'] = ['The original unbounded condition remains archived. ' * 10]
    inputs['proposals'] = [Proposal.model_validate(draft)]
    assert Draft202012Validator(proposal_schema(subject, inputs['denominators'])).is_valid([draft])
    assert compile_method_catalog(**inputs)['candidates'][0]['invalidators'] == draft['invalidators']
    assert not Draft202012Validator(proposal_schema(subject, inputs['denominators'], include_reported_eps=True)).is_valid([draft])
    assert compile_method_catalog(**inputs, include_reported_eps=True)['excluded'][0]['reason'] == 'valuation_method_invalidator_length_exceeded'
