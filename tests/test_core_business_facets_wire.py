"""New CORE representation boundaries, using fabricated sources and model output.

The actual failed production bytes are not a fixture and are never reaccepted.
Network, operating databases, model dispatch and real subprocesses are forbidden.
"""
import asyncio
from copy import deepcopy
import json
import socket
import sqlite3
import subprocess
from pathlib import Path

import pytest

from app.services import core_business_facets_wire as wire
from app.services.canonical_subject_preflight import schema_check
from app.services.contract_schema_validation import validate_json_schema
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.unified_snapshot_contract import digest
from scripts import m12ds_r4_r4_policy as policy, m12ds_r4_r4_schemas as schemas
from scripts.m12cs_r1_provider_schema import scan_provider_structured_output_schema
from tests.test_phase2_business_assessment import inputs
from tests.test_subject_partition_integration_audit import _session


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('CORE wire tests forbid network, operating DBs and real subprocesses')
    for owner, name in ((socket.socket, 'connect'), (socket.socket, 'connect_ex'),
                        (socket.socket, 'sendto'), (sqlite3, 'connect'), (subprocess, 'Popen'),
                        (asyncio, 'create_subprocess_exec')):
        monkeypatch.setattr(owner, name, denied)


def fixture(tmp_path, *, market='us', subjects=('AAA', 'BBB', 'CCC'), new=True, plan=None):
    contexts, canonical = {}, {'cores': {}}
    for ticker in subjects:
        rows, authority, economic, canonical['cores'][ticker] = inputs()
        contexts[ticker] = dict(metadata=rows, authority=authority, frozen_fact_fields=None,
            observed_propositions=policy.observations(rows, authority),
            economic_context=economic, business_assessment_version=1)
    internal = schemas.core_schema(contexts)
    session, request = _session(tmp_path, 'CORE', internal, contexts, list(subjects))
    if not new:
        return session, request, canonical, internal
    session.market, session.requests = market, tmp_path/'wire'
    if plan is not None:
        session.gen, session.source_gen = plan.cohort.run_id, plan.cohort.source_generation
    spec = dict(market=market, batch=1, subjects=list(subjects))
    session.batch_topology = lambda: [spec]
    session._core_recovery_specs = {}
    session.compact_model_input = True
    session._active_local_read = lambda: None
    request = session.capture('core', spec, contexts, internal, schemas.CORE_PROMPT)
    session.captured = {'CORE': [deepcopy(request)]}
    session.verify_model_build('CORE', request)
    output = deepcopy(canonical)
    for row in output['cores'].values():
        assessment = row['business_assessment']
        selected = {item['facet']: {k: v for k, v in item.items() if k != 'facet'}
                    for item in assessment['facets']}
        assessment['facets'] = {name: selected.get(name) for name in wire.BUSINESS_FACETS}
    return session, request, output, internal


@pytest.mark.parametrize('market', ['kr', 'us'])
@pytest.mark.parametrize('count', [0, 1, 5])
def test_capture_provider_shape_and_canonical_accept_preserve_zero_to_five_facets(tmp_path, market, count):
    session, request, output, internal = fixture(tmp_path, market=market)
    for row in output['cores'].values():
        row['business_assessment']['facets'] = {name: (
            dict(reason='주력 부문의 수요와 다른 부문의 부담을 함께 검토한다.',
                 evidence_refs=['filing:expense']) if i < count else None)
            for i, name in enumerate(wire.BUSINESS_FACETS)}
    before_output, before_internal = deepcopy(output), deepcopy(internal)
    actual_wire = request['payload']['response_schema']
    assert scan_provider_structured_output_schema(actual_wire)['status'] == 'PASS'
    assert not validate_json_schema(output, actual_wire)
    assert request['output_projection']['contract'] == wire.CONTRACT
    assert request['output_projection']['canonical_schema_sha256'] == digest(internal)
    projection = json.loads(Path(request['directory'], 'provider-wire-projection.json').read_bytes())
    assert projection['internal_semantic_schema_sha256'] == digest(internal)
    assert schema_check(internal, core=True)['wire_sha256'] == digest(actual_wire)
    assert 'at most one assessment' in request['payload']['prompt']
    assert 'Set each key to null' in request['payload']['prompt']
    assert Path(request['directory'], 'internal-semantic-schema.json').read_bytes()
    report = session.accept('CORE', request, output, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA', 'BBB', 'CCC'] and not report['rejected']
    for ticker, accepted in session.cores.items():
        facets = accepted['business_assessment']['facets']
        assert [item['facet'] for item in facets] == list(wire.BUSINESS_FACETS[:count])
        for item in facets:
            assert {k: v for k, v in item.items() if k != 'facet'} == output['cores'][ticker][
                'business_assessment']['facets'][item['facet']]
        proof = json.loads((session.sealed/'validated/CORE/1/subjects'/ticker/
                            'core-output-expansion.json').read_bytes())
        assert proof['contract'] == wire.EXPANSION and proof['subjects'] == [ticker]
    assert output == before_output and internal == before_internal


def test_distinct_supported_cash_subtopics_are_model_synthesized_and_preserved_exactly(tmp_path):
    session, request, output, _ = fixture(tmp_path, subjects=('AAA',))
    assessment = output['cores']['AAA']['business_assessment']
    parent = assessment['risk_materiality'][0]['evidence_refs'][0]
    reason = '영업현금과 투자 부담을 함께 검토하되 운전자본의 부담 및 반대 근거를 구분한다.'
    assessment['facets']['CASH_AND_CAPITAL'] = dict(reason=reason,
                                                  evidence_refs=[parent, 'filing:expense'])
    original = deepcopy(output)
    session.accept('CORE', request, output)  # Same path used by an isolated research subject.
    rows = session.cores['AAA']['business_assessment']['facets']
    cash = next(row for row in rows if row['facet'] == 'CASH_AND_CAPITAL')
    assert cash == dict(facet='CASH_AND_CAPITAL', reason=reason,
                        evidence_refs=[parent, 'filing:expense'])
    assert session.cores['AAA']['business_assessment']['risk_materiality'] == assessment['risk_materiality']
    assert output == original


@pytest.mark.parametrize('fault,classification,code', [
    ('missing_key', 'PROVIDER_SCHEMA_FAILURE', 'missing_required'),
    ('unknown_key', 'PROVIDER_SCHEMA_FAILURE', 'additional_property'),
    ('legacy_array', 'PROVIDER_SCHEMA_FAILURE', 'type_mismatch'),
    ('foreign_ref', 'PROVIDER_SCHEMA_FAILURE', 'no_anyOf_match'),
    ('too_many_refs', 'PROVIDER_SCHEMA_FAILURE', 'no_anyOf_match'),
    ('duplicate_ref', 'SEMANTIC_REJECT', 'core_business_context_ref'),
    ('numeric_reason', 'SEMANTIC_REJECT', 'core_business_reason_needs_qualitative_text'),
    ('missing_risk', 'SEMANTIC_REJECT', 'core_business_risk_coverage'),
    ('wrong_risk_level', 'SEMANTIC_REJECT', 'core_business_risk_parent_or_materiality'),
])
def test_one_bad_keyed_subject_keeps_good_peers_and_original_guards(tmp_path, fault, classification, code):
    session, request, output, _ = fixture(tmp_path)
    a = output['cores']['BBB']['business_assessment']
    facets = a['facets']
    row = facets['EARNINGS_QUALITY']
    if fault == 'missing_key': del facets['PER_SHARE']
    elif fault == 'unknown_key': facets['UNOWNED'] = None
    elif fault == 'legacy_array': a['facets'] = [dict(facet='EARNINGS_QUALITY', **row)]
    elif fault == 'foreign_ref': row['evidence_refs'] = ['other-subject:ref']
    elif fault == 'too_many_refs': row['evidence_refs'] *= 5
    elif fault == 'duplicate_ref': row['evidence_refs'] *= 2
    elif fault == 'numeric_reason': row['reason'] = '임의 수익은 123원이다.'
    elif fault == 'missing_risk': a['risk_materiality'] = []
    elif fault == 'wrong_risk_level': a['risk_materiality'][0]['assessment'] = 'CURRENT_MATERIAL'
    original = deepcopy(output)
    report = session.accept('CORE', request, output, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA', 'CCC'] and set(session.cores) == {'AAA', 'CCC'}
    assert set(report['rejected']) == {'BBB'}
    assert report['rejected']['BBB']['classification'] == classification
    assert any(code in error for error in report['rejected']['BBB']['errors'])
    assert output == original


def test_legacy_distinct_duplicate_facets_still_reject_without_repair(tmp_path):
    session, request, output, _ = fixture(tmp_path, new=False)
    a = output['cores']['BBB']['business_assessment']
    row = deepcopy(a['facets'][0])
    row['reason'] = '다른 사업부의 비용 부담도 남아 있다.'
    row['evidence_refs'] = a['risk_materiality'][0]['evidence_refs'][:1]
    a['facets'].append(row)
    original = deepcopy(output)
    report = session.accept('CORE', request, output, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA', 'CCC']
    assert report['rejected']['BBB']['errors'] == ['core_business_facet_duplicate_or_unknown']
    assert 'output_projection' not in request and output == original


@pytest.mark.parametrize('fault', ['contract', 'canonical_schema_sha256', 'wire_schema_sha256', 'wire'])
def test_new_output_projection_is_bound_to_exact_frozen_schema(tmp_path, fault):
    session, request, output, _ = fixture(tmp_path)
    if fault == 'wire':
        request['payload']['response_schema']['properties']['cores']['properties']['AAA'][
            'properties']['business_assessment']['properties']['facets']['additionalProperties'] = True
        request['payload_sha256'] = digest(request['payload'])
    else:
        request['output_projection'][fault] = 'unbound'
    session.captured['CORE'] = [deepcopy(request)]
    with pytest.raises(ValueError, match='(output_projection|wire_projection_drift)'):
        session.accept('CORE', request, output, isolate_output=True)
    assert not session.cores and not session._accepted_batches


def test_json_duplicate_keys_rejected_only_for_explicit_new_core_contract():
    raw = b'{"cores":{"AAA":{"facets":{"PROFIT_ENGINE":null,"PROFIT_ENGINE":{}}}}}'
    projection = {'contract': wire.CONTRACT}
    with pytest.raises(ValueError, match='core_facet_duplicate_json_key'):
        wire.decode_response(raw, stage='CORE', output_projection=projection)
    assert wire.decode_response(raw, stage='CORE') == json.loads(raw)
    assert wire.decode_response(raw, stage='B', output_projection=projection) == json.loads(raw)
    with pytest.raises(ValueError, match='core_facet_non_json_number'):
        wire.decode_response(b'{"value":NaN}', stage='CORE', output_projection=projection)


def test_non_business_schema_and_preflight_remain_identity_projection():
    internal = schemas.obj({'cores': schemas.obj({'AAA': schemas.obj({'claims': schemas.refs([])})})})
    projected, receipt = wire.project_schema(internal)
    from scripts.m12cs_r1_provider_schema import project_provider_wire_schema
    assert (projected, receipt) == project_provider_wire_schema(internal)
    assert 'output_projection' not in receipt


@pytest.mark.parametrize('duplicate_key', [False, True])
def test_actual_bridge_records_original_wire_and_replays_same_contract(tmp_path, duplicate_key):
    from types import SimpleNamespace
    from app.services.production_runtime_bridge import ProductionRuntimeBridgeV1
    from app.services.vnext_execution_profile import SOL_HIGH_V2
    from tests.test_model_retry_v2 import admitted, accept_before
    from tests.test_subject_partition_schedule import attempt_for

    plan, budget, _ = admitted(tmp_path/'budget', core=True)
    accept_before(plan, budget, 'CORE')
    session, request, output, _ = fixture(tmp_path/'live', plan=plan)
    raw = json.dumps(output, ensure_ascii=False, separators=(',', ':')).encode()
    if duplicate_key:
        raw = raw.replace(b'"PROFIT_ENGINE":null',
                          b'"PROFIT_ENGINE":null,"PROFIT_ENGINE":null', 1)
    calls = []

    async def fabricated_response(payload, *, stage, slot_scope, **kwargs):
        calls.append(stage)
        budget.consume(None, stage, digest(payload), slot_scope=slot_scope, attempt=attempt_for(2))
        return raw

    bridge = ProductionRuntimeBridgeV1.__new__(ProductionRuntimeBridgeV1)
    bridge._native_owner_parents = {}
    bridge.execution_profile = SOL_HIGH_V2
    bridge.child_binding = {'include_summary': True}
    bridge.model = SimpleNamespace(call_budget=budget, request=fabricated_response)
    result = asyncio.run(bridge._invoke(session, 'CORE', request, tmp_path/'model'))
    assert calls == ['CORE']
    assert (tmp_path/'model/attempt-1/response.raw').read_bytes() == raw
    assert result['output_projection'] == request['output_projection']
    assert result['response_form_failure'] is duplicate_key
    assert result['output'] == (None if duplicate_key else output)
    if duplicate_key:
        assert not session.cores and set(session.unissued) == {'AAA', 'BBB', 'CCC'}
        assert {row['classification'] for row in result['subject_partition']['rejected'].values()} == {
            'RESPONSE_FORM_FAILURE'}
    else:
        assert set(session.cores) == {'AAA', 'BBB', 'CCC'} and not session.unissued
    restored, frozen, _, _ = fixture(tmp_path/'readback', plan=plan)
    slot = next(slot for slot in plan.slots if slot.stage == 'CORE' and slot.batch_id == 1)
    bridge._restore_row(restored, 'CORE', frozen, result, budget, slot.slot_id)
    assert restored.cores == session.cores and restored.unissued == session.unissued
    assert budget.run_ledger.state()['http_total'] == 0


def test_cold_stage_storage_preserves_new_core_duplicate_json_key_rejection(tmp_path):
    from tests.test_subject_partition_cold_read import _cycle, _seal_stages, _read
    case = _cycle(tmp_path, form_failure=True,
        form_failure_raw=b'{"cores":{},"cores":{}}',
        core_output_projection={'contract': wire.CONTRACT})
    _seal_stages(case)
    before = case['budget'].journal.path.read_bytes()
    result = _read(case)
    assert result['unissued'] == list(case['plan'].cohort.market_subjects['us'])
    assert result['timeout_retries'] == 0 and result['physical_attempts'] == 3
    assert case['budget'].journal.path.read_bytes() == before
    assert case['budget'].run_ledger.state()['http_total'] == 0
