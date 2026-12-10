"""Current denominator causes stay separate from historical sample exclusions."""
from copy import deepcopy

import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as owner
from app.services.new_buyer_input_owner import official_price_diagnostics
from app.services.unified_snapshot_contract import digest
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_phase2_economic_price_methods import method_request


def view(*, qualified=False, current_reasons=(), comparable=True):
    quote = dict(value=100, currency='USD', as_of='2026-12-09', basis='regular_close')
    proof = dict(qualified=qualified, value=5 if qualified else None,
        method='REPORTED_TTM', reasons=list(current_reasons),
        currency='USD', period_start='2025-10-01', period_end='2026-09-30',
        statement_basis='CONSOLIDATED', subject_class='ORDINARY',
        evidence_refs=['source:current'], occurrence_ids=['current:eps'],
        quote_basis_comparable=comparable)
    valuation = dict(price=100, currency='USD', price_session=quote['as_of'],
        price_basis=quote['basis'], denominator_candidate_inventory=[dict(metric='basic_eps')],
        official_per_share={'PER': proof}, retained_multiple_history={'methods': {
            'PER': dict(status='INSUFFICIENT', reasons=['MISSING_HISTORICAL_PE_STATISTICS'],
                        statistics={'deduplicated_observation_count': 3})}})
    return dict(valuation_view=valuation), dict(current_price=quote), proof


@pytest.mark.parametrize('qualified,current_reasons,comparable', [
    (True, [], True),
    (False, ['DART_FY_CROSS_FILING_BASIS_UNRESOLVED'], True),
    (False, ['MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY'], True),
    (True, [], False),
    (False, [], True),
])
def test_current_causes_never_borrow_different_history_causes(qualified, current_reasons, comparable):
    data, subject, proof = view(qualified=qualified, current_reasons=current_reasons, comparable=comparable)
    before = deepcopy((data, subject))
    legacy = official_price_diagnostics(data, subject)
    result = official_price_diagnostics(data, subject, current_diagnostic_details=True)
    row = result['PER']
    assert row['current_reasons'] == current_reasons
    assert 'MISSING_HISTORICAL_PE_STATISTICS' not in row['current_reasons']
    assert row['diagnostic_sha256'] == digest(proof)
    assert row['current_basis']['period_end'] == '2026-09-30'
    assert 'value' not in row['current_basis']
    assert row['history_status'] == 'INSUFFICIENT'
    assert row['denominator_status'] == ('QUALIFIED' if qualified else 'BASIS_UNRESOLVED')
    if qualified:
        assert row['reported_per_share']['quote_basis_comparable'] is comparable
    extras = {'diagnostic_version', 'current_reasons', 'current_basis', 'diagnostic_sha256'}
    assert {key: value for key, value in row.items() if key not in extras} == legacy['PER']
    assert (data, subject) == before


@pytest.mark.parametrize('qualified', [True, False])
def test_source_use_block_is_visible_in_current_cause_without_exporting_blocked_refs(qualified):
    data, subject, _ = view(qualified=qualified)
    diagnostic = official_price_diagnostics(data, subject, current_diagnostic_details=True)
    original = deepcopy(diagnostic)
    model_input = owner.semantic_input(method_request(with_ranges=False))
    projected = owner.economic_price_diagnostics(diagnostic, model_input, blocked=['source:current', 'current:eps'])
    row = projected['official']['PER']
    assert row['denominator_status'] == 'BASIS_UNRESOLVED'
    assert row['current_reasons'] == ['SOURCE_USE_RESTRICTED']
    assert row['current_basis']['evidence_refs'] == []
    assert row['current_basis']['occurrence_ids'] == []
    assert 'reported_per_share' not in row
    assert diagnostic == original


def test_current_diagnostic_metadata_reaches_new_wire_without_changing_valuation_authority():
    data, subject, _ = view(current_reasons=['DART_FY_CROSS_FILING_BASIS_UNRESOLVED'])
    args = inputs()
    frozen = args['v1_request']
    frozen['subject']['economic_context'] = dict(observations=[], relationships=[])
    frozen['subject']['official_price_diagnostics'] = official_price_diagnostics(
        data, subject, current_diagnostic_details=True)
    frozen['output_schema'] = base.output_schema(frozen['subject'])
    frozen['request_sha256'] = digest({key: value for key, value in frozen.items() if key != 'request_sha256'})
    before = deepcopy(args)
    request = owner.build_request(**args, step2_quality=True, compact_wire=True)
    payload = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])
    semantic = owner.semantic_input(request)
    row = payload['input']['economic_price_diagnostics']['official']['PER']
    assert row['current_reasons'] == ['DART_FY_CROSS_FILING_BASIS_UNRESOLVED']
    assert row['diagnostic_version'] == 'official-current-denominator-diagnostic-v1'
    assert semantic['economic_price_diagnostics']['arithmetic_count'] == 0
    assert semantic['economic_price_diagnostics']['selectable_count'] == 0
    assert semantic['valuation_evaluability']['usable_valuation_metric_refs']
    assert args == before
