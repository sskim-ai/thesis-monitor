"""Independent output/custody separation through actual domain validators.

All owners below are fabricated fixtures. No collection, model, subprocess or
database operation is permitted. Existing response bytes are not repaired.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services import canonical_monitoring_domain as domain
from app.services.canonical_subject_preflight import synthetic_shape_probe
from app.services.model_subject_partition import (
    ResponseValidationError, response_receipt_is_subject_error,
)
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.unified_snapshot_contract import digest
from tests.test_c41_combined_retry import offline as offline

SUBJECTS = ['AAA', 'BBB', 'CCC']


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False))


def _session(tmp_path, stage, schema, contexts, subjects=SUBJECTS):
    session = ProductionMonitoringSession.__new__(ProductionMonitoringSession)
    session._verify_native_source = lambda: None
    session._manual_source_owner = session._pending_output = None
    session._accepted_batches, session._failed_batches = set(), set()
    session.batch_local_dependencies = True
    session.sealed = tmp_path/'sealed'
    session.cores, session.arows, session.brows = {}, {}, {}
    session.valuation_method_bundles, session.unissued = {}, {}
    session.limits = {name:{} for name in ('core','pass-a','pass-b')}
    session.prepared = {t:{'mode':'EVIDENCE_BASED'} for t in subjects}
    session.gen, session.source_gen = 'execution', 'source'
    session.projected = {'us':{'packet':{'assessment_date':'2026-09-17'}}}
    session.source = {'valuation_contexts':{t:None for t in subjects}}
    payload = dict(input=deepcopy(contexts), prompt='synthetic frozen context', response_schema=schema)
    request = dict(market='us', batch=1, subjects=list(subjects), directory=str(tmp_path/'request'),
        payload=payload, payload_sha256=digest(payload), internal_schema_sha256=digest(schema))
    _write(tmp_path/'request/internal-semantic-schema.json', schema)
    _write(tmp_path/'request/subject-context.json', contexts)
    session.captured = {stage:[request]}
    return session, request


def _a_fixture(tmp_path):
    from tests.test_m12ds_r1_pass_a_axis_refs import bound
    from scripts.m12cr_r1_typed_quality_contract import project_business_evidence_quality
    contexts, inputs = {}, {}
    for ticker in SUBJECTS:
        contexts[ticker], inputs[ticker] = bound(ticker=ticker)
        contexts[ticker]['business_evidence_quality_state'] = project_business_evidence_quality(
            {'business_quality_expected':False})
    schema = domain.owner.future_pass_a_batch_schema(subjects=SUBJECTS,
        subject_contexts=contexts, source_use_inputs=inputs)
    session, request = _session(tmp_path, 'A', schema, contexts)
    session.actx = contexts
    session.catalogs = {t:inputs[t]['catalog'] for t in SUBJECTS}
    session.chains = {t:inputs[t]['chain'] for t in SUBJECTS}
    session.subjects = {t:{'decision_evidence':inputs[t]['source_metadata']} for t in SUBJECTS}
    session.gen = inputs['AAA']['execution_generation_id']
    session.source_gen = inputs['AAA']['source_generation_id']
    return session, request, synthetic_shape_probe(schema)


def test_actual_a_language_rejection_preserves_both_peers_and_original_raw(tmp_path):
    session, request, raw = _a_fixture(tmp_path)
    raw['classifications']['BBB']['archetype_rationale'] = '현재가 기준으로 기업을 분류한다.'
    before = deepcopy(raw)
    report = session.accept('A', request, raw, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA', 'CCC']
    assert set(report['rejected']) == {'BBB'} and set(session.arows) == {'AAA','CCC'}
    assert '현재가' in str(report['rejected']['BBB']['errors'])
    assert raw == before


def test_actual_a_source_use_current_input_failure_cannot_be_quarantined(tmp_path):
    session, request, raw = _a_fixture(tmp_path)
    session.subjects['BBB']['decision_evidence'][0]['statement'] += ' unbound source mutation'
    with pytest.raises(ValueError, match='source_use_current_input') as exc:
        session.accept('A', request, raw, isolate_output=True)
    assert not isinstance(exc.value, ResponseValidationError)
    assert ('A',1) not in session._accepted_batches
    assert not (session.sealed/'validated/A/1/subject-validation.json').exists()
    assert 'CCC' not in session.arows
    semantic = json.loads((session.sealed/'validated/A/1/subjects/BBB/semantic.json').read_bytes())
    assert any('source_use_current_input' in error for error in semantic['errors'])


@pytest.mark.parametrize('code', [
    'identity_mismatch:market', 'subject_order_or_cardinality_mismatch',
    'BBB:source_use_projection_or_binding_required',
    'BBB:source_use_current_input:source_generation_id_mismatch',
    'BBB:source_use_pass_a_archetype:source_use_projection_missing:none',
    'BBB:source_use_pass_a_archetype:source_use_binding_invalid:none',
    'BBB:source_use_pass_a_tier:source_use_cross_subject_ref:claim:peer',
    'BBB:source_use_pass_a_tier:source_use_legacy_binding_forbidden:none',
    'BBB:source_use_pass_a_tier:source_use_subject_missing:none',
    'BBB:source_use_pass_a_tier:future_unknown_source_error:claim:ref',
    'BBB:unknown_future_validator_failure',
])
def test_unknown_identity_and_source_receipts_always_fail_closed(tmp_path, code):
    receipt = dict(contract='m12cq-pass-a-semantic-validation-v1', status='FAIL',
        errors=['BBB:tier_claim_ref_outside_subject',code])
    session = ProductionMonitoringSession.__new__(ProductionMonitoringSession)
    session._pending_output = ('pass-a',)
    with pytest.raises(ValueError) as exc:
        session.receipt(tmp_path/'receipt.json', receipt)
    assert not isinstance(exc.value, ResponseValidationError)
    assert json.loads((tmp_path/'receipt.json').read_bytes()) == receipt


@pytest.mark.parametrize('code', [
    'BBB:archetype_claim_ref_outside_subject',
    'BBB:source_use_pass_a_archetype:source_use_ref_unknown:claim:absent',
    'BBB:source_use_pass_a_tier:source_use_ref_forbidden:claim:context',
    'BBB:source_use_pass_a_archetype:source_use_required_ref_missing:none',
])
def test_selected_model_ref_errors_are_local_only_during_a_acceptance(tmp_path, code):
    receipt = dict(contract='m12cq-pass-a-semantic-validation-v1', status='FAIL', errors=[code])
    session = ProductionMonitoringSession.__new__(ProductionMonitoringSession)
    session._pending_output = ('pass-a',)
    with pytest.raises(ResponseValidationError, match=code):
        session.receipt(tmp_path/'output.json', receipt)
    session._pending_output = None
    with pytest.raises(ValueError) as exc:
        session.receipt(tmp_path/'input.json', receipt)
    assert not isinstance(exc.value, ResponseValidationError)


def test_nested_normalization_receipt_preserves_specific_output_diagnostic():
    nested = dict(contract='m12cr-pass-a-normalization-validation-v1', status='FAIL',
        shape={'status':'PASS'}, legacy_semantic=dict(status='FAIL',
            contract='m12cq-pass-a-semantic-validation-v1', errors=['BBB:premium_without_structural_improvement_ref']))
    from app.services.model_subject_partition import response_errors
    assert response_receipt_is_subject_error(nested, stage='pass-a')
    assert response_errors(nested) == ['BBB:premium_without_structural_improvement_ref']
    nested['legacy_semantic']['errors'].append('BBB:source_use_current_input:owner_drift')
    assert not response_receipt_is_subject_error(nested, stage='pass-a')
    assert not response_receipt_is_subject_error(dict(status='FAIL',errors=['unknown_policy']), stage='pass-b')


def test_actual_core_materialization_isolates_only_bad_business_rationale(tmp_path):
    from tests.test_phase2_business_assessment import inputs
    contexts, raw = {}, {'cores':{}}
    for ticker in SUBJECTS:
        rows, authority, economic, raw['cores'][ticker] = inputs()
        contexts[ticker] = dict(metadata=rows, authority=authority, frozen_fact_fields=None,
            observed_propositions=domain.c.policy.observations(rows,authority),
            economic_context=economic, business_assessment_version=1)
    schema = domain.c.schemas.core_schema(contexts)
    session, request = _session(tmp_path, 'CORE', schema, contexts)
    raw['cores']['BBB']['business_assessment']['risk_materiality'][0]['reason'] = '임의 수익은 123원이다.'
    report = session.accept('CORE', request, raw, isolate_output=True)
    assert report['accepted_subjects'] == ['AAA','CCC']
    assert report['rejected']['BBB']['errors'] == ['core_business_reason_needs_qualitative_text']
    assert set(session.cores) == {'AAA','CCC'}


def _b_fixture(tmp_path, *, calibration=False, subjects=SUBJECTS):
    from tests.test_m12ds_r3_policy import source
    from tests.test_m12ds_r2_judgment_policy import bind, decision, nested
    from app.services.current_fresh_valuation import CurrentMultiple, CurrentValuationView
    from app.services.provider_valuation_calibration_context import calibration_context, with_axis_refs
    cores, chains, catalogs, metadata, caps, contexts, schemas, values = {}, {}, {}, {}, {}, {}, {}, {}
    ranges = dict(fundamental_valid=False, compensating_discount=False,
        fundamental_entry_status='UNRESOLVED', fundamental_entry_confidence='UNRESOLVED',
        option=dict(low=None, high=None, method_family=None, evidence_refs=[], currency='USD'))
    snapshots = {}
    for ticker in subjects:
        rows, authority = source(20,0)
        obs = next(iter(domain.c.policy.observations(rows,authority).values()))
        cores[ticker] = domain.c.policy.materialize_core(ticker, {'claims':[
            dict(effect=obs['effect'],text='Observed business improvement.',evidence_refs=[obs['source_ref']],
                observation_ids=[obs['observation_id']],materiality='CONTEXT_ONLY')]}, rows,authority)
        chains[ticker],catalogs[ticker] = bind(cores[ticker],rows,ticker=ticker)
        metadata[ticker] = {'decision_evidence':rows}
        caps[ticker] = domain.c.policy.axis_capability(cores[ticker],chains[ticker],catalogs[ticker],rows)
        row = decision(caps[ticker]); row['directional_buy_score'] = 6.5
        values[ticker] = nested(row)
        contexts[ticker] = {'synthetic':ticker}
        schemas[ticker] = domain.c.schemas.decision_schema(caps[ticker],ranges,{})
        snapshots[ticker] = None
        if calibration:
            view = CurrentValuationView(ticker=ticker,security_id='synthetic:'+ticker,run_id='source',
                currency='USD',price=100,price_session='2026-09-17',price_basis='close',
                price_context_sha256='a'*64,security_sha256='b'*64,financial_projection_sha256='c'*64,
                owner_output_sha256='d'*64,metrics=tuple(CurrentMultiple(metric=metric,status='UNAVAILABLE',
                    numerator=100,source_method='fixture',input_hashes=('a'*64,),denial_reason='UNAVAILABLE')
                    for metric in ('PER','PBR','fPER')))
            snapshots[ticker] = contexts[ticker]['valuation_context'] = calibration_context(view)
            schemas[ticker] = with_axis_refs(schemas[ticker],snapshots[ticker])
            for axis in ('holder','new_buyer'):
                values[ticker][axis+'_axis'][axis+'_valuation_refs'] = []
    schema = domain.c.schemas.obj({'decisions':domain.c.schemas.obj(schemas)})
    session, request = _session(tmp_path,'B',schema,contexts,subjects)
    session.cores, session.chains, session.catalogs, session.subjects = cores,chains,catalogs,metadata
    session.caps,session.bctx = caps,contexts
    session.entries,session.ranges = {t:{} for t in subjects},{t:deepcopy(ranges) for t in subjects}
    session.source['valuation_contexts'] = snapshots
    return session,request,{'decisions':values}


def test_actual_b_calibration_output_rejects_only_bad_subject(tmp_path):
    session,request,raw = _b_fixture(tmp_path,calibration=True)
    raw['decisions']['BBB']['overall']['overall_reason'] = 'PER supports the business BUY decision.'
    before = deepcopy(raw)
    report = session.accept('B',request,raw,isolate_output=True)
    assert report['accepted_subjects'] == ['AAA','CCC']
    assert report['rejected']['BBB']['errors'] == ['valuation_overall_reason_scope']
    assert set(session.brows) == {'AAA','CCC'} and before == raw


def test_actual_b_frozen_calibration_drift_remains_global(tmp_path):
    session,request,raw = _b_fixture(tmp_path,calibration=True)
    session.source['valuation_contexts']['BBB']['context_sha256'] = 'e'*64
    with pytest.raises(ValueError,match='valuation_context_hash_mismatch') as exc:
        session.accept('B',request,raw,isolate_output=True)
    assert not isinstance(exc.value,ResponseValidationError)
    assert ('B',1) not in session._accepted_batches and 'CCC' not in session.brows


@pytest.mark.parametrize('stage', ['CORE','A','B'])
def test_actual_unknown_limit_gap_is_subject_local_without_direction(tmp_path,stage):
    from tests.test_r2b_r2_contract import unknown_fixture
    raw, recovery, _ = unknown_fixture()
    recovery['source-recovery:second'] = {'kind':'QUALIFIED_FINANCIAL_LINEAGE'}
    raw['unknowns'].append('source-recovery:second')
    # Both lists pass their exact enum/uniqueness schema, but recovery sets differ.
    output_key = {'CORE':'cores','A':'classifications','B':'decisions'}[stage]
    schema = domain.c.schemas.obj({output_key:domain.c.schemas.obj({}),
        'limits':domain.c.schemas.obj({'BBB':domain.c.unknown_schema(recovery)})})
    session,request = _session(tmp_path,stage,schema,{'BBB':{'recovery':recovery}},['BBB'])
    session.prepared['BBB'] = {'mode':'UNKNOWN_LIMIT','recovery':recovery}
    report = session.accept(stage,request,{output_key:{},'limits':{'BBB':raw}},isolate_output=True)
    assert report['accepted_subjects'] == []
    assert report['rejected']['BBB']['errors'] == ['recovery_gap_mismatch']
    assert all(not rows for rows in session.limits.values())


def _direct_b(session, request, raw, directory):
    spec = {key:request[key] for key in ('market','batch','subjects')}
    session._pending_output = ('pass-b',spec,request,raw,directory)
    try:
        domain.CanonicalMonitoringDomain.pass_b(session,spec,request)
    finally:
        session._pending_output = None


@pytest.mark.parametrize('fault,local', [('choice',True),('source_zone',False),('capability',False)])
def test_actual_b_tactical_output_vs_source_and_capability(tmp_path,fault,local):
    session,request,raw = _b_fixture(tmp_path,subjects=['AAA'])
    if fault == 'choice':
        raw['decisions']['AAA']['tactical_choice'] = 'unknown-model-selection'
    elif fault == 'source_zone':
        raw['decisions']['AAA']['tactical_choice'] = 'source-zone'
        session.entries['AAA'] = {'tactical_candidates':[dict(candidate_id='source-zone',low=20,high=10)]}
    else:
        session.caps['AAA']['positive'] = []
    with pytest.raises(ValueError) as exc:
        _direct_b(session,request,raw,tmp_path/'direct')
    assert isinstance(exc.value,ResponseValidationError) is local
    assert 'AAA' not in session.brows


@pytest.mark.parametrize('fault', ['duplicate','empty','number','internal_ref','hash','source'])
def test_actual_b_method_review_text_is_local_but_frozen_owner_drift_is_global(tmp_path,fault):
    from tests.test_production_economic_methods import request_and_auth
    from app.services import new_buyer_request_owner as b2
    from app.services.valuation_method_scenarios import BOOK
    req,_,_ = request_and_auth(tmp_path/'method',reviewed=True)
    owned = deepcopy(b2.semantic_input(req)['valuation_method_owner']['inputs'])
    ticker = owned['subject']['ticker']
    session,request,raw = _b_fixture(tmp_path/'b',subjects=[ticker])
    session.bctx[ticker]['valuation_method_inputs'] = owned
    session.valuation_method_inputs = {ticker:owned}
    ref = owned['denominators'][0]['ref_id']
    decline = dict(reason_code='INSUFFICIENT_EVIDENCE',rationale='지속성 근거가 더 필요합니다.',evidence_refs=[ref])
    if fault=='duplicate': decline['evidence_refs'] *= 2
    elif fault=='empty': decline['rationale'] = '   '
    elif fault=='number': decline['rationale'] = '임의 배수 123배입니다.'
    elif fault=='internal_ref': decline['rationale'] = ref
    elif fault=='hash': decline['rationale'] = 'a'*64
    else: owned['receipt_sha256'] = 'f'*64
    raw['decisions'][ticker]['valuation_method_reviews'] = {BOOK:{'not_proposed':decline}}
    with pytest.raises(ValueError) as exc:
        _direct_b(session,request,raw,tmp_path/'direct')
    assert isinstance(exc.value,ResponseValidationError) is (fault != 'source')
    assert not session.valuation_method_bundles and ticker not in session.brows


@pytest.mark.parametrize('stage', ['CORE','A','B'])
def test_actual_summary_and_selected_terminal_cover_peers_and_omission(tmp_path,monkeypatch,stage):
    from types import SimpleNamespace
    from app.services import model_timeout_retry as retry, production_runtime_bridge as bridge
    from app.services.model_execution_plan import FrozenCohort
    from app.services.model_invocation_journal import read_invocation_journal
    from app.services.model_subject_partition import partition_omissions
    from app.services.research_no_send_run import MarketResearchChild, PARTIAL, RESEARCH_STAGES
    from app.services.vnext_execution_profile import SOL_HIGH_V2
    from tests.test_step2_quality_summary import _detail
    from tests.test_subject_partition_schedule import finish_schedule, SUBJECTS as cohort

    plan,budget,_,_ = finish_schedule(tmp_path,{(stage,1):(['BBB'],'SEMANTIC_REJECT')})
    journal = read_invocation_journal(budget.journal.path.read_bytes())
    omitted = partition_omissions(plan,journal['subject_partitions'],journal['bound'],journal['attempts'])
    b2 = dict(rows={slot.subjects[0]:dict(result=dict(status='PASS',ticker=slot.subjects[0],
        request_sha256=journal['bound'][slot.slot_id]['payload_sha256'],
        attempts=[dict(raw_sha256=journal['accepted'][slot.slot_id])]))
        for slot in plan.slots if slot.stage=='B2' and slot.subjects[0] not in omitted},unissued=omitted)
    owner = SimpleNamespace(relationship=lambda market:{'market':market},source=lambda market:{'market':market})
    monkeypatch.setattr(FrozenCohort,'verify_source_owner',lambda *_:None)
    child = MarketResearchChild(plan=plan,owner=owner,include_summary=True)
    generation = plan.cohort.run_id
    session = SimpleNamespace(market='us',gen=generation,limitation_subjects=set(),unissued=omitted,
        projected={'us':{'packet':{'market_context':{'session':{
            'latest_completed_regular_session_date':plan.cohort.assessment_date}}}}})
    collection = SimpleNamespace(production_envelope=SimpleNamespace(subjects=cohort))
    adapter = object.__new__(bridge.ProductionRuntimeBridgeV1)
    adapter.execution_profile,adapter.child_binding = SOL_HIGH_V2,child.binding()
    adapter._render_market = lambda _:dict(message_id='MARKET_US',text='Synthetic market',generation_id=generation)
    monkeypatch.setattr(bridge,'stock_message',lambda current,ticker,row,**kwargs:
        dict(_detail(ticker,generation),text='Synthetic accepted '+ticker))
    request = dict(stage='RENDER',snapshot_sha256=digest('synthetic source'),inputs={'B2':{'output':b2}})
    messages = adapter._final_stage_messages(request,session,collection,budget,tail=True)['messages']
    assert [m['message_id'] for m in messages] == ['MARKET_US','SUMMARY_US',*b2['rows']]
    assert 'BBB' in messages[1]['text'] and '분석 미완료' in messages[1]['text']
    assert all(m['NO_SEND'] and m['telegram_parts'] for m in messages)
    retry.verify_render_partition(messages=messages,subjects=cohort,slots=plan.slots,b2=b2,journal=journal,
        accepted_content_sha256=digest(messages),plan=plan,include_summary=True)
    terminal = dict(status=PARTIAL,child_binding=child.binding(),messages=messages,unissued=omitted,
        expected_message_count=len(child.binding()['message_ids']),messages_sha256=digest(messages),
        normal_messages_sent=False,stage_receipts=[dict(stage=s,status='PASS') for s in RESEARCH_STAGES])
    wrong = deepcopy(terminal)
    wrong['unissued']['BBB']['partition_sha256'] = digest('wrong omission proof')
    with pytest.raises(ValueError):
        budget.run_ledger.rendered_market(child,wrong)
    budget.run_ledger.rendered_market(child,terminal)
    final = budget.run_ledger.state()
    assert final['state']=='RENDERED_NO_SEND' and final['pending'] is None
    assert final['model_total']==journal['physical_calls']==len(plan.slots)-1
    assert final['http_total']==0 and not final['retry_used']


def test_existing_v2_physical_attempt_cannot_be_reopened_as_new_work(tmp_path):
    from app.services.production_model_profile import SolHighCallBudget
    from tests.test_model_retry_v2 import admitted, POLICY
    from tests.test_subject_partition_schedule import call
    plan,budget,_ = admitted(tmp_path,core=True)
    call(plan,budget,plan.slots[0],1)
    before = budget.journal.path.read_bytes()
    with pytest.raises(ValueError,match='model_timeout_campaign_restart_not_allowed'):
        SolHighCallBudget(plan=plan,approved_max_invocations=budget.maximum,approved_plan_sha256=plan.sha256,
            journal_path=budget.journal.path,run_ledger=budget.run_ledger,b2_retry_policy=POLICY)
    assert budget.journal.path.read_bytes()==before
