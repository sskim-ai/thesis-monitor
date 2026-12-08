"""Coverage for narrowly scoped research citation membership warnings."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.dated_research_model import digest, encoded, validate_output
from app.services.research_valuation_v2 import PROFILE
from scripts.dated_research_dispatch import prepare_input


CLOSURE = Path(__file__).resolve().parents[2]
ORIGINAL = CLOSURE / 'private/approved-model-C-20261115/BLIND/response.json'
MEMBERSHIP = 'citation_axis_ref_membership'
WARNING = MEMBERSHIP + '_implicit_financial'
MISMATCH = 'numeric_value_unit_period_basis_mismatch'


@pytest.fixture(scope='module')
def sealed():
    pins = json.loads((CLOSURE / 'report/MODEL_C_BINDING.json').read_bytes())
    catalog = json.loads(Path(pins['catalog']['path']).read_bytes())
    stock = Path(catalog['research']['086450']['MODEL_B']['stock']['path'])
    prepared = prepare_input(
        Path(pins['private_input_path']), source_sha256=pins['input_sha256'],
        prompt_sha256=pins['prompt_sha256'], receipt_dir=stock.parent, receipt_name=stock.name,
        ticker='086450', as_of=pins['separately_dated']['kiwoom_retrieval'],
    )
    return ORIGINAL.read_bytes(), prepared, pins


@pytest.fixture
def sample(sealed):
    raw, prepared, _ = sealed
    response = json.loads(raw)
    # Isolate the original tenth citation and one control. The complete archived
    # BLIND is validated separately in the offline replay process.
    citations = response['citations']
    response['citations'] = [citations[9], citations[0]]
    args = dict(view=deepcopy(prepared.view), binding=prepared.binding, stage='BLIND',
                catalog=deepcopy(prepared.catalog))
    return response, args


def test_exact_archived_financial_citation_survives_without_rewriting(sample, sealed, caplog):
    response, args = sample
    citation = response['citations'][0]
    assert citation == json.loads(sealed[0])['citations'][9]
    assert citation['ref'] not in response[citation['axis']]['refs']
    assert encoded(validate_output(encoded(response), **args)) == encoded(response)
    assert caplog.messages == [f'{WARNING} axis={citation["axis"]} ref={citation["ref"]}']
    assert ORIGINAL.read_bytes() == sealed[0]


def test_missing_changed_value_and_incompatible_unit_block(sample, caplog):
    response, args = sample
    for key, value in (('value', 509832000001), ('unit', 'USD')):
        invalid = deepcopy(response)
        invalid['citations'][0][key] = value
        with pytest.raises(ValueError, match=MISMATCH):
            validate_output(encoded(invalid), **args)
    invalid = deepcopy(response)
    del invalid['citations'][0]['value']
    with pytest.raises(ValueError, match='Field required'):
        validate_output(encoded(invalid), **args)
    ref = response['citations'][0]['ref']
    args['catalog']['numeric_facts'] = [fact for fact in args['catalog']['numeric_facts'] if fact['ref'] != ref]
    with pytest.raises(ValueError, match=MISMATCH):
        validate_output(encoded(response), **args)
    assert not caplog.messages


def test_wrong_reporting_period_statement_basis_or_path_blocks(sample):
    response, args = sample
    for key, value in (('period', '2025-01-01/2025-06-30'), ('basis', 'consolidated half_year'),
                       ('path', 'fields.prior_comparable_value')):
        invalid = deepcopy(response)
        invalid['citations'][0][key] = value
        with pytest.raises(ValueError, match=MISMATCH):
            validate_output(encoded(invalid), **args)


def test_unknown_ref_cross_ticker_and_unlinked_axis_block(sample):
    response, args = sample
    citation = response['citations'][0]
    for key, value, error in (('ref', citation['ref'] + ':unknown', MEMBERSHIP),
                              ('axis', 'unknown_axis', 'citation_unknown_axis'),
                              ('axis', 'market_expectations', MEMBERSHIP)):
        invalid = deepcopy(response)
        invalid['citations'][0][key] = value
        with pytest.raises(ValueError, match=error):
            validate_output(encoded(invalid), **args)
    anchor, *unrelated = response[citation['axis']]['refs']
    invalid = deepcopy(response)
    invalid[citation['axis']]['refs'] = unrelated
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(invalid), **args)
    refs = args['catalog']['refs']
    for entry, field in ((refs[citation['ref']]['fields'], 'source_ticker'),
                         (refs[anchor]['original_context'], 'ticker')):
        original = entry[field]
        entry[field] = '005930'
        with pytest.raises(ValueError, match=MEMBERSHIP):
            validate_output(encoded(response), **args)
        entry[field] = original


def test_nonfinancial_or_unauthorized_price_facts_remain_outside_exception(sample):
    response, args = sample
    citation = response['citations'][0]
    catalog = args['catalog']
    for kind in ('research_dated_thesis_sr_reference_only', 'external_stock_chart_reference',
                 'research_provider_ratio_qualitative_analysis'):
        ref = next(ref for ref, row in catalog['refs'].items() if row['kind'] == kind)
        fact = next((item for item in catalog['numeric_facts'] if item['ref'] == ref), {**citation, 'ref': ref})
        invalid = deepcopy(response)
        invalid['citations'][0] = {**fact, 'axis': citation['axis']}
        with pytest.raises(ValueError, match=MEMBERSHIP):
            validate_output(encoded(invalid), **args)
    citation['path'] = 'row.close'
    args['catalog']['numeric_facts'].append({k: v for k, v in citation.items() if k != 'axis'})
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(response), **args)


def test_negated_valuation_is_retained_and_price_claim_stays_blocked(sample, sealed):
    response, args = sample
    original = json.loads(sealed[0])['valuation']
    assert '저평가나 절대 적정가의 판정이 아니다' in original['statement']
    assert validate_output(encoded(response), **args)['valuation'] == original
    response['valuation']['statement'] += ' 목표 주가 30,000원이 타당하다.'
    with pytest.raises(ValueError, match='research_valuation_unsupported_relative_or_price_claim'):
        validate_output(encoded(response), **args)


def test_duplicate_citation_adds_no_ref_or_score_and_legacy_rule_stays_strict(sample, caplog):
    response, args = sample
    citation = response['citations'][0]
    response['citations'].append(deepcopy(citation))
    assert validate_output(encoded(response), **args) == response
    assert sum(WARNING in line for line in caplog.messages) == 1
    del args['view'][PROFILE]
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(response), **args)


def test_final_model_b_catalog_and_c_nonissuance_are_preserved(sealed):
    _, _, pins = sealed
    raw = Path(pins['catalog']['path']).read_bytes()
    assert digest(raw) == pins['catalog']['sha256']
    entries = json.loads(raw)['research']['086450']
    assert set(entries) == {'MODEL_A', 'MODEL_B'}
    accepted = entries['MODEL_B']['accepted']
    raw_b = Path(accepted['path']).read_bytes()
    assert digest(raw_b) == accepted['sha256']
    model_b = json.loads(raw_b)
    assert [model_b[axis]['state'] for axis in ('overall', 'newbuyer', 'holder_virtual', 'valuation')] == [
        'HOLD', 'WAIT', 'HOLDABLE', 'UNKNOWN',
    ]
    assert model_b['valuation']['confidence'] == 'LOW' and model_b['NO_SEND'] is True
