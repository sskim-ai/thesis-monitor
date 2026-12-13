"""Changed failure-reporting boundary only; no collection, admission or model run."""

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app.services import exact_research_source as exact_source
from app.services import selected_source_preparation as preparation
from app.services.fresh_financial_stock_owner import BusinessMandatorySourceIncomplete


def sample_result(*, complete=False, census=None, subjects=('XYZ',)):
    rows = []
    for ticker in subjects:
        cells = [dict(metric='PER', category='DEPOSITARY_OR_ADR_CONVERSION',
                      coverage_disposition='UNRESOLVED', owner_state='UNKNOWN',
                      owner_contract='provider-native-valuation-snapshot-v1', owner_ref='a'*64,
                      input_sha256='b'*64, missing_fields=['depositary_specific_eligibility_decision'],
                      denial_reason_codes=[]),
                 dict(metric='PBR', category='PROVIDER_SECURITY_BINDING',
                      coverage_disposition='PROVEN_APPLICABLE', owner_state='DENIED',
                      owner_contract='provider-native-valuation-snapshot-v1', owner_ref='c'*64,
                      input_sha256='d'*64, missing_fields=[],
                      denial_reason_codes=['UNAVAILABLE_SECURITY_IDENTITY'])]
        rows.append(dict(ticker=ticker, categories=cells))
    return dict(coverage=dict(rows=rows, coverage_complete=complete, receipt_sha256='e'*64),
                census=census, contexts={t: {'context': t} for t in subjects})


def make_error(result=None, *, subjects=('XYZ',), market='us'):
    return preparation.SelectedSourceCoverageIncomplete(
        plan=SimpleNamespace(market=market, generation_id='SYNTHETIC_SOURCE',
                             plan_sha256='f'*64, subjects=subjects),
        result=result or sample_result(subjects=subjects),
        collection_receipt_sha256='1'*64, input_seal_sha256='2'*64)


def test_context_distinguishes_unresolved_from_denied_without_changing_error_code():
    error = make_error()
    assert isinstance(error, ValueError)
    assert str(error) == 'selected_original_coverage_required_cells_incomplete'
    context = error.source_context
    assert (context['unresolved_cells'], context['denied_cells'], context['total_cells']) == (1, 1, 2)
    assert context['coverage_complete'] is context['census_present'] is False
    assert context['source_plan_sha256'] == 'f'*64
    assert context['collection_receipt_sha256'] == '1'*64
    assert context['coverage_input_sha256'] == '2'*64
    assert context['coverage_receipt_sha256'] == 'e'*64
    assert context['cells'][0]['missing_fields'] == ['depositary_specific_eligibility_decision']
    assert context['cells'][1]['denial_reason_codes'] == ['UNAVAILABLE_SECURITY_IDENTITY']


def test_multisubject_diagnostic_is_deterministic_and_keeps_kr_code():
    result = sample_result(subjects=('123456', '654321'))
    first = make_error(result, subjects=('123456', '654321'), market='kr').source_context
    result['coverage']['rows'].reverse()
    for row in result['coverage']['rows']:
        row['categories'].reverse()
    second = make_error(result, subjects=('654321', '123456'), market='kr').source_context
    assert first == second
    assert {c['ticker'] for c in first['cells']} == {'123456', '654321'}
    assert first['subjects'] == ['123456', '654321']


def test_diagnostic_is_bounded_and_does_not_copy_transport_or_numeric_payloads():
    subjects = tuple('X' + str(n).zfill(3) for n in range(25))
    result = sample_result(subjects=subjects)
    for row in result['coverage']['rows']:
        for cell in row['categories']:
            cell.update(raw='PRIVATE_RAW', value=9876543.21,
                        source_url='https://example.invalid/?token=PRIVATE_CREDENTIAL',
                        prompt='PRIVATE_PROMPT', owner_contract='Bearer PRIVATE_CREDENTIAL')
            cell['missing_fields'] += ['https://example.invalid', 'api_key', 'token=PRIVATE_CREDENTIAL',
                                       'PRIVATE FREE TEXT', '9'*120] + ['field_' + str(n) for n in range(20)]
    before = deepcopy(result)
    context = make_error(result, subjects=subjects).source_context
    serialized = json.dumps(context)
    assert result == before
    assert len(context['cells']) == 32 and context['cells_omitted'] == 18
    assert context['subjects_total'] == 25 and len(context['subjects']) == 20
    assert context['subjects_omitted'] == 5
    assert context['unresolved_cells'] == context['denied_cells'] == 25
    assert all(c['owner_state'] == 'UNKNOWN' for c in context['cells'][:25])
    assert all(len(c['missing_fields']) <= 6 for c in context['cells'])
    assert len(serialized.encode()) < 32*1024
    for private in ('PRIVATE', 'https:', 'api_key', 'token=', '9876543.21', 'prompt', 'source_url'):
        assert private not in serialized


@pytest.mark.parametrize('complete,census,expected_failure', [(True, {}, False), (False, None, True), (True, None, True)])
def test_actual_coverage_gate_keeps_normal_result_and_enriches_only_existing_failure(
        monkeypatch, tmp_path, complete, census, expected_failure):
    from app.services import current_source_coverage, provider_valuation_calibration_context
    from app.services.selected_source_plan import SelectedRequestPlan
    from app.services.selected_source_composition import SelectedSourceRunBinding
    plan = SimpleNamespace(market='us', subjects=('XYZ',), generation_id='SYNTHETIC_SOURCE', plan_sha256='f'*64)
    binding = SimpleNamespace(child_id=plan.generation_id, market='us', subjects=plan.subjects,
                              request_plan_sha256=plan.plan_sha256)
    monkeypatch.setattr(SelectedRequestPlan, 'model_validate', lambda *a, **k: plan)
    monkeypatch.setattr(SelectedSourceRunBinding, 'model_validate', lambda *a, **k: binding)
    monkeypatch.setattr(provider_valuation_calibration_context, 'calibration_context', lambda view: view)
    monkeypatch.setattr(current_source_coverage, 'seal_inputs', lambda *a, **k: {'receipt_sha256': '2'*64})
    result = sample_result(complete=complete, census=census)
    monkeypatch.setattr(current_source_coverage, 'compose', lambda *a, **k: result)
    before = deepcopy(result)
    args = dict(root=tmp_path, frozen={'plan': {}, 'security_records': [{'ticker': 'XYZ'}]},
                whole={'seed': {}, 'packets': {'us': {'stocks': {'XYZ': {'valuation_view': {'context': 'XYZ'}}}}}},
                collection_seal_sha256='1'*64)
    if expected_failure:
        with pytest.raises(preparation.SelectedSourceCoverageIncomplete) as caught:
            preparation.coverage_and_forward(**args)
        assert caught.value.source_context['coverage_complete'] is complete
        assert caught.value.source_context['census_present'] is False
        assert exact_source._record_source_validation_failure(tmp_path, caught.value)
        recorded = json.loads((tmp_path/'source-validation-failure.json').read_bytes())
        assert recorded['code'] == preparation.SelectedSourceCoverageIncomplete.code
        assert recorded['origin']['file'] == 'app/services/selected_source_preparation.py'
        assert recorded['origin']['function'] == 'coverage_and_forward'
        assert recorded['source_context'] == caught.value.source_context
    else:
        actual, forward = preparation.coverage_and_forward(**args)
        assert actual is result and forward == {}
    assert result == before


def test_coverage_failure_prevents_source_admission_and_model_plan(monkeypatch, tmp_path):
    from app.services import canonical_source_composition, canonical_source_inputs
    from app.services import scoped_monitoring_research, model_execution_plan
    error = make_error()
    inputs = {'stock_inputs': {'XYZ': {'fresh_financial_binding': {'financial_inputs': {}}}}}
    monkeypatch.setattr(canonical_source_inputs, 'build_source_replay_inputs', lambda *a, **k: inputs)
    monkeypatch.setattr(canonical_source_composition, 'compose_source_owners', lambda **k: {})
    def incomplete(**kwargs):
        raise error
    def unexpected(*args, **kwargs):
        pytest.fail('failed coverage must not admit Source or compile a model plan')
    monkeypatch.setattr(preparation, 'coverage_and_forward', incomplete)
    monkeypatch.setattr(scoped_monitoring_research, 'prepare_exact_research_source', unexpected)
    monkeypatch.setattr(model_execution_plan, 'compile_model_plan', unexpected)
    with pytest.raises(preparation.SelectedSourceCoverageIncomplete) as caught:
        preparation.prepare_child(root=tmp_path, frozen={'selected_market': 'us'}, outcome={}, policy=None,
                                  registration_owner=None, enabled=True)
    assert caught.value is error


@pytest.mark.parametrize('kind', ['coverage', 'business', 'generic'])
def test_existing_failure_receipt_accepts_only_known_context_types(tmp_path, kind):
    error = (make_error() if kind == 'coverage' else
             BusinessMandatorySourceIncomplete(market='us', ticker='XYZ',
                 mandatory_missing=['EXPECTED_BUSINESS_QUALITY_OWNER_OUTPUT_MISSING'], unregistered_fields=[])
             if kind == 'business' else ValueError('source_failed'))
    if kind == 'generic':
        error.source_context = {'raw': 'PRIVATE_PAYLOAD'}
    assert exact_source._record_source_validation_failure(tmp_path, error)
    payload = json.loads((tmp_path/'source-validation-failure.json').read_bytes())
    assert payload['error_type'] == type(error).__name__
    assert payload.get('source_context') == (error.source_context if kind != 'generic' else None)
    assert 'PRIVATE_PAYLOAD' not in json.dumps(payload)


@pytest.mark.parametrize('write_error', [PermissionError('PRIVATE_PATH'), OSError('PRIVATE_DISK'), ValueError('PRIVATE_BUDGET')])
def test_diagnostic_write_error_does_not_replace_original_failure(tmp_path, monkeypatch, write_error):
    original = make_error()
    calls = []
    def fail(*args, **kwargs):
        calls.append((args, kwargs))
        raise write_error
    monkeypatch.setattr(exact_source, 'durable_json', fail)
    with pytest.raises(preparation.SelectedSourceCoverageIncomplete) as caught:
        try:
            raise original
        except preparation.SelectedSourceCoverageIncomplete as error:
            assert exact_source._record_source_validation_failure(tmp_path, error) is False
            raise
    assert caught.value is original and len(calls) == 1
    assert original.__notes__ == ['source_validation_diagnostic_write_failed']
    assert 'PRIVATE' not in str(original) + str(original.__notes__)
    assert not (tmp_path/'source-validation-failure.json').exists()


def test_existing_exclusive_failure_receipt_is_never_overwritten(tmp_path):
    path = tmp_path/'source-validation-failure.json'
    original = b'{"original":"preserved failure"}\n'
    path.write_bytes(original)
    error = make_error()
    assert exact_source._record_source_validation_failure(tmp_path, error) is False
    assert path.read_bytes() == original
    assert str(error) == preparation.SelectedSourceCoverageIncomplete.code

