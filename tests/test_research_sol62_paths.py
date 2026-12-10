"""Explicit new exact policy at MCP plan, stored envelopes and publisher boundary."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from app.services.analysis_topology import INTEGRATED, INTEGRATED_CONTRACT
from app.services import canonical_research_publication as publication
from app.services.common_research_policy import common_profile, common_stages, execution_fields
from app.services.dated_research_model import digest, encoded
from app.services.research_request_storage import save_stage_request
from app.services.unified_run_artifacts import durable_json
from app.services.vnext_execution_profile import SOL_62_HIGH_V1
from scripts import common_research_execution as execution
from scripts.on_demand_research_execution import compile_plan
from test_common_research_bridge import job_factory  # noqa: F401
from test_canonical_research_publication import make_common_archive, json_sha
from test_research_holder_context import research_case, payload  # noqa: F401
from app.services.research_holder_context import bound_common_holder_context


DECLARED = dict(execution_profile=SOL_62_HIGH_V1.contract, analysis_topology=INTEGRATED)


def test_new_plan_transport_and_legacy_plan_remain_distinct(job_factory):
    jobs = job_factory()
    request = dict(ticker='ZZXQ', market='US', exchange='NYSE', request_id='sol62-new')
    jobs.policy['common_research']['markets']['us'].update(maximum_model_attempts=9, **DECLARED)
    result = jobs.request(request)
    record = jobs.request_record(request['request_id'])['execution']
    plan = compile_plan(record, output=jobs.runs)
    assert execution_fields(plan) == DECLARED
    assert plan['model_stages'] == ['MARKET','BUSINESS_CORE','INVESTMENT_DECISION']
    assert plan['model_profile']['model'] == 'gpt-6.2-sol'
    assert plan['execution_window_budget']['first_model_attempts'] == 3
    assert plan['maximum_model_attempts'] == 9
    assert plan['execution_window_budget']['maximum_bound_excluding_source_seconds'] == 4290
    assert result['approval_plan']['execution_profile'] == SOL_62_HIGH_V1.contract
    frame = execution.common_transport(record, plan, json_sha(plan), 1)
    assert execution_fields(frame['request_scope']) == DECLARED
    bad = deepcopy(plan)
    bad['execution_profile'] = 'SOL_61_HIGH_EXECUTION_V2'
    with pytest.raises(ValueError, match='execution_policy_changed'):
        execution.common_transport(record, bad, json_sha(bad), 1)
    assert not list(jobs.runs.iterdir())


@pytest.mark.parametrize('change', [
    dict(execution_profile='SOL_61_HIGH_EXECUTION_V2'), dict(analysis_topology='CANONICAL_PRODUCTION'),
    dict(maximum_model_attempts=15),
])
def test_mcp_explicit_profile_budget_mismatch_fails_before_queue(job_factory, change):
    jobs = job_factory()
    config = jobs.policy['common_research']
    config['markets']['us'].update(maximum_model_attempts=9, **DECLARED)
    config['markets']['us'].update(change)
    with pytest.raises(ValueError):
        common_profile(config, 'us')


def integrated_archive(root):
    # Synthetic identity/Source is retained only to exercise the publisher's
    # storage and contract checks. A stub cold result below is not live proof.
    accepted = make_common_archive(root/'legacy')
    accepted['request_scope'].update(max_model_attempts=9, **DECLARED)
    terminal = accepted['terminal']
    child = terminal['child_binding']
    child['analysis_topology'] = INTEGRATED
    admission = accepted['source_proof']['research_scope']
    admission['scope'].update(max_model_attempts=9, **DECLARED)
    root.mkdir(parents=True, exist_ok=True)
    durable_json(root/'source/exact-research-admission.json', admission)
    cycle = root/'unified-snapshot-runs'/child['run_id']
    snapshot = dict(child_binding=child, collection=dict(
        production_envelope=dict(generation_id=child['run_id']), market=child['market'],
        monitoring_input=dict(source_generation_id=child['source_generation'])))
    outputs, receipts, proofs = {}, [], {}
    for stage in common_stages(accepted['request_scope'])[1:]:
        request = dict(contract=INTEGRATED_CONTRACT, run_id=child['run_id'], stage=stage,
            snapshot_sha256=json_sha(snapshot), snapshot=snapshot, inputs=dict(outputs), configuration_sha256='c'*64)
        pins = save_stage_request(cycle, request)
        output = (dict(messages=terminal['messages']) if stage == 'RENDER' else
                  dict(content_sha256=terminal['messages_sha256'], message_count=len(terminal['messages']))
                  if stage == 'VALIDATE' else {'synthetic_stage': stage})
        value = dict(runtime_contract=INTEGRATED_CONTRACT, run_id=child['run_id'], generation_id=child['run_id'],
            snapshot_sha256=json_sha(snapshot), request_sha256=json_sha(request), stage=stage,
            status='PASS', errors=[], output=output)
        folder = cycle/stage.lower()
        durable_json(folder/'response.json', value)
        outputs[stage] = value
        receipts.append(dict(stage=stage, status='PASS', response_sha256=json_sha(value), **pins))
        proofs[stage] = dict(response_sha256=json_sha(value), **pins,
            request_ref=str((folder/'request.json').relative_to(root)),
            response_ref=str((folder/'response.json').relative_to(root)),
            response_file_sha256=digest((folder/'response.json').read_bytes()))
    terminal['stage_receipts'] = receipts
    accepted['stage_proofs'] = proofs
    durable_json(cycle/'terminal.json', terminal)
    accepted['terminal_file']['sha256'] = digest((cycle/'terminal.json').read_bytes())
    accepted['accounting']['model_invocations'] = 3
    return accepted


def test_publisher_new_five_receipts_requires_pinned_cold_engine(tmp_path, monkeypatch):
    accepted = integrated_archive(tmp_path/'common')
    with pytest.raises(ValueError, match='integrated_reader_pin_required'):
        publication.validate_stage_artifacts(accepted, tmp_path/'common')
    seen = []
    monkeypatch.setattr(execution, 'cold_integrated_readback', lambda value, root, pin: seen.append((value,pin)))
    publication.validate_stage_artifacts(accepted, tmp_path/'common', engine_config={'test_pin': True})
    assert len(seen) == 1 and seen[0][1] == {'test_pin': True}
    assert not (tmp_path/'common/unified-snapshot-runs'/accepted['terminal']['child_binding']['run_id']/'b2').exists()
    damaged = deepcopy(accepted)
    damaged['stage_proofs']['INVESTMENT_DECISION']['response_sha256'] = 'f'*64
    with pytest.raises(ValueError, match='stage_artifact_changed'):
        publication.validate_stage_artifacts(damaged, tmp_path/'common', engine_config={'test_pin': True})


def test_cold_reader_output_is_bound_to_actual_counts_and_messages(tmp_path, monkeypatch):
    accepted = integrated_archive(tmp_path/'common')
    monkeypatch.setattr(execution, '_verify_release', lambda cfg: (tmp_path, Path('/bin/python'), tmp_path/'policy'))
    report = dict(status=accepted['terminal']['status'], unissued=[], analysis_topology=INTEGRATED,
        execution_profile=SOL_62_HIGH_V1.contract, actual_model_stages=['MARKET','BUSINESS_CORE','INVESTMENT_DECISION'],
        plan_sha256=accepted['model_plan_sha256'], physical_attempts=3, count=2, separate_b2_model_calls=0,
        message_sha256={row['message_id']:json_sha(row) for row in accepted['rendered']['messages']})
    def completed(*args, **kwargs):
        assert '-I' in args[0] and '-B' in args[0]
        return SimpleNamespace(stdout=json.dumps(report).encode())
    monkeypatch.setattr(execution.subprocess, 'run', completed)
    assert execution.cold_integrated_readback(accepted, tmp_path/'common', {'test':True}) == report
    report['physical_attempts'] = 2
    with pytest.raises(ValueError, match='integrated_readback_changed'):
        execution.cold_integrated_readback(accepted, tmp_path/'common', {'test':True})


def test_integrated_holder_uses_actual_private_input_without_b2_authority(tmp_path, research_case):
    stock, original = research_case
    projection = bound_common_holder_context(original, stock)
    scope = make_common_archive(tmp_path/'seed')['request_scope']
    scope.update(ticker=original['ticker'], analysis_as_of=original['analysis_as_of'],
        stock_receipt_sha256=original['stock_receipt_sha256'], context_sha256=projection['sha256'])
    from test_canonical_research_publication import PINS
    archive = make_common_archive(tmp_path/'old', dict(request_scope=scope, holder_context=projection, **PINS),
                                  model_adjudicated=True)
    old_folder = tmp_path/'old/unified-snapshot-runs'/archive['terminal']['child_binding']['run_id']/'b2'/scope['ticker']
    request = json.loads((old_folder/'request.json').read_bytes())
    accepted = json.loads((old_folder/'accepted.json').read_bytes())
    accepted.pop('authorization_sha256')
    accepted.update(execution_origin=INTEGRATED, separate_b2_model_call=False)
    holder = deepcopy(archive['holder']['finding'])
    holder['canonical_b2_sha256'] = json_sha(accepted)
    folder = tmp_path/'integrated'/scope['ticker']
    prepared = {'context': deepcopy(request['provider_request']['input'])}
    receipt = {'model_dispatch_authority':False, 'separate_b2_model_call':False}
    for name, value in (('derived-request.json',request), ('accepted.json',accepted),
                        ('integrated-build.json',prepared), ('render-receipt.json',receipt)):
        durable_json(folder/name, value)
    row = {'result':accepted, 'render_receipt':receipt}
    publication._check_integrated_holder_model_artifacts(folder, holder, accepted, row)
    assert not (folder/'authorization.json').exists()
    prepared['context']['personal_holder_context']['projection']['context']['independent_analysis'] = {'changed': True}
    durable_json(folder/'integrated-build.json', prepared)
    with pytest.raises(ValueError, match='integrated_holder_input_changed'):
        publication._check_integrated_holder_model_artifacts(folder, holder, accepted, row)


def test_actual_subprocess_calls_existing_engine_cold_reader(monkeypatch):
    root_value, engine_value = os.environ.get('TM_SYNTHETIC_EXACT_COLD'), os.environ.get('TM_ENGINE_CHECKOUT')
    if not root_value or not engine_value:
        pytest.skip('requires separate engine checkout and explicitly synthetic cold archive')
    root, engine = Path(root_value), Path(engine_value)
    accepted = json.loads((root/'RESULT.json').read_bytes())
    accepted['request_scope'] = DECLARED
    # Only the release installation gate is substituted: working-tree changes
    # have not been committed. The subprocess and full engine reader are real.
    monkeypatch.setattr(execution, '_verify_release', lambda config: (engine, Path(sys.executable), root/'policy'))
    before = {str(p):digest(p.read_bytes()) for p in root.rglob('*') if p.is_file()}
    report = execution.cold_integrated_readback(accepted, root, {'synthetic_fixture': True})
    assert report['physical_attempts'] == 3 and report['analysis_topology'] == INTEGRATED
    assert report['actual_model_stages'] == ['MARKET','BUSINESS_CORE','INVESTMENT_DECISION']
    assert before == {str(p):digest(p.read_bytes()) for p in root.rglob('*') if p.is_file()}


def test_real_engine_non_first_holder_option_is_bound_at_mcp_boundary(tmp_path):
    location = os.environ.get('TM_INTEGRATED_HOLDER_OPTIONS')
    if not location:
        pytest.skip('requires explicitly synthetic output of real engine build/accept owners')
    fixture = json.loads(Path(location).read_bytes())
    prepared, derived = fixture['request'], fixture['result']
    request, accepted = derived['b2_request'], derived['b2_accepted']
    private = request.get('semantic_input', request['provider_request']['input'])['personal_holder_context']
    adjudicated = accepted['output']['new_buyer_shadow']['personal_holder_review']
    holder = dict(context_sha256=private['context_sha256'], projection_sha256=private['projection_sha256'],
        quantitative_context=private['quantitative_context'], review=adjudicated['review'],
        canonical_b2_sha256=json_sha(accepted), adjudication=dict(contract=publication.HOLDER_ADJUDICATION,
            b2_request_sha256=json_sha(request), request_context_sha256=json_sha(private),
            output=adjudicated, review_sha256=json_sha(adjudicated)))
    # Only this helper's focused holder linkage is exercised. The complete cold
    # reader/receipt chain is separately tested by the real subprocess test.
    receipt = dict(model_dispatch_authority=False, separate_b2_model_call=False)
    folder = tmp_path/'actual-owner-output'
    for name, value in (('integrated-build.json',prepared), ('derived-decision.json',derived),
                        ('derived-request.json',request), ('accepted.json',accepted),
                        ('render-receipt.json',receipt)):
        durable_json(folder/name, value)
    row = dict(result=accepted, render_receipt=receipt)
    before = {p.name:p.read_bytes() for p in folder.iterdir()}
    publication._check_integrated_holder_model_artifacts(folder, holder, accepted, row)
    assert before == {p.name:p.read_bytes() for p in folder.iterdir()}
    assert derived['b_row']['tactical_choice'] == 'selected-zone'
    assert not (folder/'authorization.json').exists()
    prepared['context']['tactical_options'][1]['personal_holder_quantitative_context'] = deepcopy(
        prepared['context']['tactical_options'][0]['personal_holder_quantitative_context'])
    durable_json(folder/'integrated-build.json', prepared)
    with pytest.raises(ValueError, match='integrated_holder_option_changed'):
        publication._check_integrated_holder_model_artifacts(folder, holder, accepted, row)
