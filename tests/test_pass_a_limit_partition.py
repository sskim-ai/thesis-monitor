"""A successful limited subject must not enter the nonempty ordinary A owner.

Synthetic frozen context and real domain acceptance; no collection or model calls.
"""
from copy import deepcopy
import json

import pytest
from pydantic import ValidationError

from app.services import canonical_monitoring_domain as domain
from app.services.canonical_subject_preflight import synthetic_shape_probe
from app.services.model_subject_partition import ResponseValidationError
from tests.test_m12ds_r1_pass_a_axis_refs import bound
from tests.test_r2b_r2_contract import unknown_fixture
from tests.test_subject_partition_integration_audit import _session
from scripts.m12cr_r1_typed_quality_contract import project_business_evidence_quality


def fixture(tmp_path, subjects, limited, *, bad_limit=False):
    ordinary = [t for t in subjects if t not in limited]
    contexts, inputs, prepared, limit_rows = {}, {}, {}, {}
    for ticker in ordinary:
        contexts[ticker], inputs[ticker] = bound(ticker=ticker)
        contexts[ticker]['business_evidence_quality_state'] = project_business_evidence_quality(
            {'business_quality_expected':False})
        prepared[ticker] = {'mode':'EVIDENCE_BASED'}
    schema = domain.owner.future_pass_a_batch_schema(subjects=ordinary,
        subject_contexts=contexts, source_use_inputs=inputs)
    output = synthetic_shape_probe(schema)
    for ticker in limited:
        row, recovery, _ = unknown_fixture()
        if bad_limit:
            recovery['source-recovery:second'] = {'kind':'QUALIFIED_FINANCIAL_LINEAGE'}
            row['unknowns'].append('source-recovery:second')
        prepared[ticker] = {'mode':'UNKNOWN_LIMIT','recovery':recovery}
        limit_rows[ticker] = row
    schema = domain.add_limits(schema, prepared, subjects)
    if limited:
        output['limits'] = limit_rows
    frozen = {t:contexts[t] if t in contexts else
              {'ticker':t,'decision_mode':'UNKNOWN_LIMIT','recovery':prepared[t]['recovery']}
              for t in subjects}
    session, request = _session(tmp_path,'A',schema,frozen,list(subjects))
    session.prepared = prepared
    session.actx = contexts
    session.catalogs = {t:inputs[t]['catalog'] for t in ordinary}
    session.chains = {t:inputs[t]['chain'] for t in ordinary}
    session.subjects = {t:{'decision_evidence':inputs[t]['source_metadata']} for t in ordinary}
    if ordinary:
        session.gen = inputs[ordinary[0]]['execution_generation_id']
        session.source_gen = inputs[ordinary[0]]['source_generation_id']
    session.limitation_subjects = frozenset(limited)
    session.cohort_subjects = lambda: tuple(subjects)
    session.batch_topology = lambda: [dict(market='us',batch=1,subjects=list(subjects))]
    return session, request, output


def assert_mixed(tmp_path, subjects, *, isolate=True):
    session, request, output = fixture(tmp_path,subjects,('LIMIT',))
    before = deepcopy(output)
    report = session.accept('A',request,output,isolate_output=isolate)
    if isolate:
        assert report['accepted_subjects'] == list(subjects) and not report['rejected']
        limit_dest = session.sealed/'validated/A/1/subjects/LIMIT'
        assert json.loads((limit_dest/'LIMIT-limit-validation.json').read_bytes())['status']=='PASS'
        assert json.loads((limit_dest/'accepted.json').read_bytes()) == []
        assert not (limit_dest/'materialization.json').exists()
        assert not (limit_dest/'semantic.json').exists()
    assert ('A',1) in session._accepted_batches and set(session.arows)=={'NORMAL'}
    assert session.limits['pass-a']=={'LIMIT':before['limits']['LIMIT']}
    assert output==before and session._pending_output is None
    # The existing downstream owner must keep the limit out of ordinary B/B2.
    session.limits['core'] = deepcopy(before['limits'])
    assert session.limitation_decision('LIMIT')==before['limits']['LIMIT']
    assert session.ordinary_subjects()==('NORMAL',)
    assert session.decision_batch_topology()==[dict(market='us',batch=1,subjects=['NORMAL'])]


def test_mixed_a_limit_first(tmp_path):
    assert_mixed(tmp_path,('LIMIT','NORMAL'))


def test_mixed_a_limit_last(tmp_path):
    assert_mixed(tmp_path,('NORMAL','LIMIT'))


def test_mixed_a_nonpartitioned(tmp_path):
    assert_mixed(tmp_path,('LIMIT','NORMAL'),isolate=False)


@pytest.mark.parametrize('isolate',[True,False])
def test_all_limited_a_does_not_invent_classifications(tmp_path,isolate):
    session, request, output = fixture(tmp_path,('LIMIT','OTHER'),('LIMIT','OTHER'))
    before = deepcopy(output)
    report = session.accept('A',request,output,isolate_output=isolate)
    if isolate:
        assert report['accepted_subjects']==['LIMIT','OTHER'] and not report['rejected']
        destinations = [session.sealed/'validated/A/1/subjects'/t for t in ('LIMIT','OTHER')]
    else:
        destinations = [session.sealed/'validated/A/1']
    for dest in destinations:
        assert json.loads((dest/'accepted.json').read_bytes())==[]
        assert not (dest/'materialization.json').exists()
        assert not (dest/'semantic.json').exists()
    assert ('A',1) in session._accepted_batches and not session.arows
    assert session.limits['pass-a']==before['limits'] and output==before
    assert not session.ordinary_subjects() and not session.decision_batch_topology()


def test_invalid_limit_does_not_poison_valid_ordinary_peer(tmp_path):
    session,request,output = fixture(tmp_path,('LIMIT','NORMAL'),('LIMIT',),bad_limit=True)
    report = session.accept('A',request,output,isolate_output=True)
    assert report['accepted_subjects']==['NORMAL']
    assert report['rejected']['LIMIT']['errors']==['recovery_gap_mismatch']
    assert set(session.arows)=={'NORMAL'} and not session.limits['pass-a']


def test_invalid_ordinary_does_not_discard_valid_limit(tmp_path):
    session,request,output = fixture(tmp_path,('LIMIT','NORMAL'),('LIMIT',))
    output['classifications']['NORMAL']['archetype_rationale']='현재가 기준으로 기업을 분류한다.'
    report = session.accept('A',request,output,isolate_output=True)
    assert report['accepted_subjects']==['LIMIT'] and set(report['rejected'])=={'NORMAL'}
    assert not session.arows and set(session.limits['pass-a'])=={'LIMIT'}


def test_ordinary_source_drift_remains_fatal(tmp_path):
    session,request,output = fixture(tmp_path,('LIMIT','NORMAL'),('LIMIT',))
    session.subjects['NORMAL']['decision_evidence'][0]['statement'] += ' unbound source mutation'
    with pytest.raises(ValueError,match='source_use_current_input') as exc:
        session.accept('A',request,output,isolate_output=True)
    assert not isinstance(exc.value,ResponseValidationError)
    assert ('A',1) not in session._accepted_batches
    assert not (session.sealed/'validated/A/1/subject-validation.json').exists()


def test_empty_ordinary_envelope_still_rejected():
    with pytest.raises(ValidationError,match='classifications'):
        domain.owner.PassABatchOutput.model_validate(dict(
            contract='m12cq-pass-a-archetype-regime-v1',generation_id='execution',
            packet_id='packet',market='us',assessment_date='2026-09-17',classifications=[]))
