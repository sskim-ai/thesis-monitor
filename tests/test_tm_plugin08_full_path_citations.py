"""Exercise the changed citation boundary with a subset of the sealed facts."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.dated_research_model import digest, encoded, validate_output
from app.services.research_valuation_v2 import PROFILE
from app.services.stock_chart_saved_research import saved_ticker_research
from scripts.dated_research_dispatch import prepare_input


TASK = Path(__file__).resolve().parents[2]
BLIND = TASK / 'private/approved-model-C-20261115/BLIND/response.json'
ADJ = TASK / 'private/model-C-adjudication-one-shot/approved-run/ADJUDICATION/response.json'
MEMBERSHIP = 'citation_axis_ref_membership'
NUMERIC = 'numeric_value_unit_period_basis_mismatch'


@pytest.fixture(scope='module')
def sealed():
    pins = json.loads((TASK / 'report/MODEL_C_BINDING.json').read_bytes())
    catalog = json.loads(Path(pins['catalog']['path']).read_bytes())
    stock = Path(catalog['research']['086450']['MODEL_B']['stock']['path'])
    prepared = prepare_input(
        Path(pins['private_input_path']), source_sha256=pins['input_sha256'],
        prompt_sha256=pins['prompt_sha256'], receipt_dir=stock.parent, receipt_name=stock.name,
        ticker='086450', as_of=pins['separately_dated']['kiwoom_retrieval'],
    )
    return prepared, pins


def scoped_sample(sealed, *, blind=False):
    prepared, _ = sealed
    response = json.loads((BLIND if blind else ADJ).read_bytes())
    citations = response['citations']
    response['citations'] = [citations[9 if blind else 5], citations[0]]
    args = dict(view=deepcopy(prepared.view), binding=prepared.binding, stage=response['stage'],
                catalog=deepcopy(prepared.catalog))
    return response, args


def prior_pair(response, args):
    citation = response['citations'][0]
    refs = args['catalog']['refs']
    past = refs[citation['ref']]
    current = next(refs[ref] for ref in response['valuation']['refs'] if
                   refs[ref].get('fields', {}).get('metric') == past['fields']['metric'])
    return past, current


@pytest.mark.parametrize('explicit', (True, False), ids=('declared', 'supplement'))
def test_same_document_h1_citation_remains_bound(sealed, caplog, explicit):
    response, args = scoped_sample(sealed, blind=True)
    citation = response['citations'][0]
    refs = response[citation['axis']]['refs']
    assert citation['basis'] == 'separate half_year_before_sales_discounts'
    if explicit:
        refs.append(citation['ref'])
    assert validate_output(encoded(response), **args) == response
    assert sum(MEMBERSHIP in message for message in caplog.messages) == int(not explicit)


def test_prior_quarter_supports_the_same_lineage_across_filings(sealed, caplog):
    response, args = scoped_sample(sealed)
    past, current = prior_pair(response, args)
    assert past['source_sha256'] != current['source_sha256']
    assert past['fields']['source_receipt'] != current['fields']['source_receipt']
    assert past['fields']['issuer_id'] == current['fields']['issuer_id']
    assert past['fields']['comparison_eligible'] is False and past['fields']['direction_allowed'] is False
    assert encoded(validate_output(encoded(response), **args)) == encoded(response)
    assert any(MEMBERSHIP in message and 'axis=valuation' in message for message in caplog.messages)


def test_real_h1_fact_cannot_fill_an_unrelated_consolidated_quarter_anchor(sealed):
    response, args = scoped_sample(sealed, blind=True)
    h1 = response['citations'][0]
    refs = args['catalog']['refs']
    owner_sha = refs[h1['ref']]['source_sha256']
    quarter = next(ref for ref, row in refs.items() if row.get('fields', {}).get('metric') == 'revenue')
    refs[quarter]['source_sha256'] = owner_sha
    if 'original_raw_sha256' in refs[quarter]['fields']:
        refs[quarter]['fields']['original_raw_sha256'] = owner_sha
    response[h1['axis']]['refs'] = [quarter]
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(response), **args)


@pytest.mark.parametrize(('field', 'invalid'), (
    ('period', '2025-01-01/2025-06-30'),
    ('period', '2026-04-01/2026-06-30'),
    ('basis', 'separate SINGLE_QUARTER'),
    ('unit', 'USD'),
    ('unit', 'KRW_million'),
    ('path', 'fields.prior_comparable_value'),
    ('value', 18058.134181),
    ('value', 18058134182),
), ids=('h1-swap', 'year-swap', 'basis', 'currency', 'scale', 'path', 'rescaled-value', 'value'))
def test_lookalike_numbers_cannot_substitute_for_the_exact_fact(sealed, field, invalid):
    response, args = scoped_sample(sealed)
    response['citations'][0][field] = invalid
    with pytest.raises(ValueError, match=NUMERIC):
        validate_output(encoded(response), **args)


def test_unknown_absent_ticker_and_issuer_mismatches_are_rejected(sealed):
    response, args = scoped_sample(sealed)
    prior = response['citations'][0]
    ref = prior['ref']
    invalid = deepcopy(response)
    invalid['citations'][0]['ref'] += ':missing'
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(invalid), **args)
    without_number = deepcopy(args)
    without_number['catalog']['numeric_facts'] = [fact for fact in args['catalog']['numeric_facts'] if fact['ref'] != ref]
    with pytest.raises(ValueError, match=NUMERIC):
        validate_output(encoded(response), **without_number)
    for field, wrong in (('source_ticker', '005930'), ('issuer_id', 'DART:99999999'), ('metric', 'revenue'),
                         ('unit_scale', 1000000), ('period_start', '2025-01-01')):
        mutated = deepcopy(args)
        mutated['catalog']['refs'][ref]['fields'][field] = wrong
        with pytest.raises(ValueError, match=MEMBERSHIP):
            validate_output(encoded(response), **mutated)


def test_each_filing_must_remain_pinned_to_its_own_numeric_source(sealed):
    response, args = scoped_sample(sealed)
    past, current = prior_pair(response, args)
    held = past['source_sha256']
    past['fields']['original_raw_sha256'] = current['source_sha256']
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(response), **args)
    past['fields']['original_raw_sha256'] = held
    ref = response['citations'][0]['ref']
    original = next(row for row in args['view']['financial_numeric_catalog'] if row['ref'] == ref)
    original['source_sha'] = current['source_sha256']
    with pytest.raises(ValueError, match='citation_financial_source_binding_mismatch'):
        validate_output(encoded(response), **args)


@pytest.mark.parametrize('axis', ('market_expectations', 'technical_price_structure', 'not_an_axis'))
def test_wrong_axis_cannot_borrow_financial_evidence(sealed, axis):
    response, args = scoped_sample(sealed)
    response['citations'][0]['axis'] = axis
    expected = 'citation_unknown_axis' if axis == 'not_an_axis' else MEMBERSHIP
    with pytest.raises(ValueError, match=expected):
        validate_output(encoded(response), **args)


def test_price_and_relative_assertions_remain_blocked_but_qualitative_valuation_passes(sealed):
    response, args = scoped_sample(sealed, blind=True)
    response['valuation']['statement'] = '보고된 영업 개선과 순이익 둔화를 고려할 때 질적으로 중립이다. 목표주가와 상대 저평가는 산정하지 않았다.'
    assert validate_output(encoded(response), **args)['valuation']['state'] == 'MIXED'
    for statement in ('목표 주가 30,000원이 타당하다.', '현재 주가는 30,000원이다.', '상대 20% 저평가가 확정됐다.'):
        variant = deepcopy(response)
        variant['valuation']['statement'] = statement
        with pytest.raises(ValueError, match='research_valuation_unsupported_relative_or_price_claim'):
            validate_output(encoded(variant), **args)


def test_ratio_sr_and_stock_keep_their_explicit_use_boundaries(sealed):
    response, args = scoped_sample(sealed)
    refs = args['catalog']['refs']
    for kind, error in (
        ('research_provider_ratio_qualitative_analysis', 'research_ratio_analysis_outside_valuation'),
        ('research_dated_thesis_sr_reference_only', 'dated_thesis_sr_reference_outside_scope'),
        ('external_stock_chart_reference', 'stock_chart_requires_independent_company_evidence'),
    ):
        ref = next(ref for ref, row in refs.items() if row['kind'] == kind)
        variant = deepcopy(response)
        variant['overall']['refs'] = [ref]
        with pytest.raises(ValueError, match=error):
            validate_output(encoded(variant), **args)
    del args['view'][PROFILE]
    with pytest.raises(ValueError, match=MEMBERSHIP):
        validate_output(encoded(response), **args)


def test_archived_generations_and_no_send_artifacts_keep_their_original_hashes(sealed):
    _, pins = sealed
    raw_catalog = Path(pins['catalog']['path']).read_bytes()
    assert digest(raw_catalog) == pins['catalog']['sha256']
    catalog = json.loads(raw_catalog)
    assert set(catalog['research']['086450']) == {'MODEL_A', 'MODEL_B'}
    assert saved_ticker_research(catalog, ticker='086450', research_reference='MODEL_C')['status'] == 'RESEARCH_NOT_READY'
    for pin in pins['A_B_immutable'].values():
        assert digest(Path(pin['path']).read_bytes()) == pin['sha256']
    immutable = TASK.parent / 'tm-plugin-07-20261115'
    files = json.loads((immutable / 'valuation-policy-fix-live-report/CODE_AND_INVARIANTS.json').read_bytes())['prior_files']
    assert len(files) == 18
    for path, expected in files.items():
        assert digest((immutable / path).read_bytes()) == expected
