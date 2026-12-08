"""Versioned display regression; synthetic post-acceptance values, no live grant."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services import economic_entry_review as review
from app.services.unified_snapshot_contract import digest, encoded
from tests.test_batch3b_owned_presentation import accepted


def projected(method, growth, rate):
    context, value = accepted(method)
    assumptions = value['candidate']['assumptions']['scenarios']['base']
    assumptions['sustainable_growth'] = growth
    assumptions['payout_fraction' if method == 'FY1_EPS_MULTIPLE' else 'sustainable_roe'] = rate
    original = deepcopy((context, value))
    extension = review.owned_presentation(context, value)
    assert (context, value) == original
    result = dict(value, post_selection_review=extension)
    assert {k:v for k,v in result.items() if k != 'post_selection_review'} == value
    return result


@pytest.mark.parametrize('method,growth,rate,number,qualifier,phrase', [
    ('FY1_EPS_MULTIPLE', .02, .999999, '0.00', 'POSITIVE_BELOW_DISPLAY_PRECISION',
     '0.00% (양수이나 표시 정밀도 미만)'),
    ('FY1_EPS_MULTIPLE', .02, 1., '0.00', 'EXACT_ZERO', '이익 유보율 0.00% ·'),
    ('BOOK_VALUE_MULTIPLE', 1e-7, .1, '0.00', 'POSITIVE_BELOW_DISPLAY_PRECISION',
     '0.00% (양수이나 표시 정밀도 미만)'),
    ('BOOK_VALUE_MULTIPLE', -1e-7, .1, '0.00', 'NEGATIVE_BELOW_DISPLAY_PRECISION',
     '0.00% (음수이나 표시 정밀도 미만)'),
    ('BOOK_VALUE_MULTIPLE', .02, .12, '16.67', 'NONZERO_DISPLAY', '유보율 16.67%'),
    ('BOOK_VALUE_MULTIPLE', .000005, .1, '0.01', 'NONZERO_DISPLAY', '유보율 0.01%'),
    ('BOOK_VALUE_MULTIPLE', -.000005, .1, '-0.01', 'NONZERO_DISPLAY', '유보율 -0.01%'),
])
def test_registered_zero_precision_and_text_are_consistent(method, growth, rate, number, qualifier, phrase):
    value = projected(method, growth, rate)
    assert value['post_selection_review']['version'] == review.OWNED_PRESENTATION_VERSION
    rows = review.owned_numeric_registry(value)
    first = rows[0]
    assert first['display_value'] == number and first['value'] == float(number)
    assert first['display_qualifier'] == qualifier
    text = ' '.join(review.owned_presentation_lines(value))
    if qualifier == 'EXACT_ZERO':
        assert '이익 유보율 0.00%' in text and '표시 정밀도 미만' not in text
        assert len(rows) == 1  # No division by zero, no invented reinvestment ROE.
    else:
        assert phrase in text
    if qualifier == 'NONZERO_DISPLAY':
        assert '표시 정밀도 미만' not in text
    if method == 'FY1_EPS_MULTIPLE' and rate == .999999:
        assert first['exact_fraction'] == [1, 1000000]
        assert rows[1]['display_value'] == '2000000.00'
        assert '재투자 ROE 2000000.00%' in text
    if growth < 0:
        assert '순자본환원·사업 축소 가정' in text
    assert not value['action_authority'] and not value['post_selection_review']['cross_basis_verified']


@pytest.mark.parametrize('mutation', ['qualifier', 'missing_qualifier', 'display', 'number', 'fraction', 'version'])
def test_resealed_display_metadata_tamper_is_rejected(mutation):
    value = projected('FY1_EPS_MULTIPLE', .02, .999999)
    extension = value['post_selection_review']
    row = extension['base']['registry'][0]
    if mutation == 'qualifier':
        row['display_qualifier'] = 'EXACT_ZERO'
    elif mutation == 'missing_qualifier':
        row.pop('display_qualifier')
    elif mutation == 'display':
        row['display_value'] = '0.01'
    elif mutation == 'number':
        row['value'] = .01
    elif mutation == 'fraction':
        row['exact_fraction'] = [0, 1]
    elif mutation == 'version':
        extension['version'] = review.LEGACY_OWNED_PRESENTATION_VERSION
    extension['review_sha256'] = digest({k:v for k,v in extension.items() if k != 'review_sha256'})
    with pytest.raises(ValueError, match='economic_entry_presentation_binding_changed'):
        review.owned_numeric_registry(value)
    with pytest.raises(ValueError, match='economic_entry_presentation_binding_changed'):
        review.owned_presentation_lines(value)


@pytest.mark.parametrize('case_index', [0, 1])
def test_frozen_v1_projection_registry_and_text_bytes_unchanged(case_index):
    fixture = json.loads((Path(__file__).parent/'fixtures/batch3b_presentation_v1.json').read_bytes())
    case = fixture['cases'][case_index]
    value = deepcopy(case['value'])
    value['post_selection_review'] = review.owned_presentation(case['context'], value)
    assert encoded(value) == encoded(case['expected_projection'])
    assert digest(value) == case['expected_projection_sha256']
    assert encoded(review.owned_numeric_registry(value)) == encoded(case['expected_registry'])
    assert encoded(review.owned_presentation_lines(value)) == encoded(case['expected_lines'])
    assert all('display_qualifier' not in r for r in review.owned_numeric_registry(value))


def test_near_full_payout_is_a_legal_typed_scenario_not_an_invalid_input_workaround():
    from jsonschema import Draft202012Validator
    from tests.test_valuation_method_scenarios import subject, fixture_inputs, choose
    from app.services.valuation_method_scenarios import (
        Proposal, FY1, compile_method_catalog, proposal_schema, selection_schema, accept_method_selection,
    )
    issuer = subject.__wrapped__()
    inputs = fixture_inputs(issuer, FY1)
    proposal = inputs['proposals'][0].model_dump(mode='json')
    for key, payout in [('low', .6), ('base', .999999), ('high', 1.)]:
        proposal['scenarios'][key]['payout_fraction'] = payout
    inputs['proposals'] = [Proposal.model_validate(proposal)]
    Draft202012Validator(proposal_schema(issuer, inputs['denominators'])).validate([proposal])
    catalog = compile_method_catalog(**inputs)
    candidate, = catalog['candidates']
    selected = choose('CONDITIONAL_PREFERRED', candidate['candidate_id'], boundary='base')
    Draft202012Validator(selection_schema(catalog)).validate(selected.model_dump(mode='json'))
    result = accept_method_selection(selected, catalog, expected_catalog_sha256=catalog['catalog_sha256'], **inputs)
    assert result['preferred_value'] == 119.99988
    assert result['production_authorized'] is False  # No production owner grant in this unit test.
