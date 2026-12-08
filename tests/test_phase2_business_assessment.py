from copy import deepcopy

import pytest

from app.services.canonical_monitoring_input import pass_a_business_assessment
from app.services.canonical_subject_preflight import synthetic_shape_probe
from app.services.new_buyer_v2_policy import choices
from scripts import m12ds_r4_r4_policy as policy, m12ds_r4_r4_schemas as schemas
from scripts.m12cr_shadow_contract import materialize_future_pass_a
from test_m12ds_r1_pass_a_axis_refs import bound, schema
from test_m12ds_r2_judgment_policy import bind
from test_m12ds_r3_policy import source


def inputs(active=False):
    rows, authority = source(-20, 5)
    observed = policy.observations(rows, authority)
    oid, obs = next(iter(observed.items()))
    ref = obs['source_ref']
    evidence = 'filing:cash' if active else 'filing:expense'
    economic = {'observations': [dict(ref_id=evidence, observation=dict(classification='REPORTED_RESULT')),
                                 dict(ref_id=ref, observation={})]}
    risk = dict(observation_id=oid, assessment='CURRENT_MATERIAL' if active else 'ORDINARY_BURDEN',
                reason='지급 부담이 남아 있다.' if active else '보고된 비용이 해당 기간에 집중됐다.',
                evidence_refs=[ref, evidence])
    raw = {'claims': [dict(effect=obs['effect'], text='영업이익이 감소했다.', evidence_refs=[ref],
                           observation_ids=[oid], materiality='ACTIVE_MATERIAL_RISK' if active else 'CONTEXT_ONLY')],
           'business_assessment': {'risk_materiality': [risk], 'facets': [
               dict(facet='EARNINGS_QUALITY', reason=risk['reason'], evidence_refs=[evidence])]}}
    return rows, authority, economic, raw


@pytest.mark.parametrize('active', [True, False])
def test_same_comparison_freezes_different_supported_materiality(active):
    rows, authority, economic, raw = inputs(active)
    core = policy.materialize_core('FICTIONAL', raw, rows, authority, economic_context=economic)
    chain, cat = bind(core, rows)
    cap = policy.axis_capability(core, chain, cat, rows)
    assert cap['negative'] and bool(cap['holder_risk']) is active
    assessed = core['business_assessment']
    assert assessed == raw['business_assessment']
    assert policy.visible_business_assessment(assessed, {r['ref_id'] for r in economic['observations']}) == assessed
    if active:
        assert choices(dict(business_gate={}, active_risk_refs=cap['holder_risk']), 'SUPPORTIVE')[0] == 'AVOID'
    else:
        assert assessed['risk_materiality'][0]['assessment'] == 'ORDINARY_BURDEN'
    assert policy.visible_business_assessment(assessed, set()) == {'facets': [], 'risk_materiality': []}


@pytest.mark.parametrize('fault', ['missing_risk', 'wrong_parent', 'wrong_level', 'foreign_ref', 'number', 'plan'])
def test_only_attributed_bound_materiality_and_qualitative_reasons(fault):
    rows, authority, economic, raw = inputs()
    risk = raw['business_assessment']['risk_materiality'][0]
    if fault == 'missing_risk':
        raw['business_assessment']['risk_materiality'].clear()
    elif fault == 'wrong_parent':
        risk['evidence_refs'].pop(0)
    elif fault == 'wrong_level':
        risk['assessment'] = 'CURRENT_MATERIAL'
    elif fault == 'foreign_ref':
        risk['evidence_refs'].append('another:security')
    elif fault == 'number':
        risk['reason'] = '임의 조정 이익은 123원이다.'
    else:
        economic['observations'][0]['observation']['classification'] = 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'
    with pytest.raises(ValueError):
        policy.materialize_core('FICTIONAL', raw, rows, authority, economic_context=economic)


def test_only_versioned_core_wire_requires_assessment():
    rows, authority, economic, _ = inputs()
    ctx = dict(metadata=rows, authority=authority, observed_propositions=policy.observations(rows, authority),
               economic_context=economic)
    row = lambda: schemas.core_schema({'NEW': ctx})['properties']['cores']['properties']['NEW']
    assert 'business_assessment' not in row()['required']
    ctx['business_assessment_version'] = 1
    assert 'business_assessment' in row()['required']
    refs = row()['properties']['business_assessment']['properties']['facets']['items']['properties']['evidence_refs']
    assert set(refs['items']['enum']) == {r['ref_id'] for r in economic['observations']}


def test_archetype_cites_visible_filing_without_granting_tier_or_price():
    ticker = 'UNSEEN'
    ctx, args = bound([['CONTEXT', 'PASS_A_ARCHETYPE']], ticker=ticker)
    from scripts.m12cr_r1_typed_quality_contract import project_business_evidence_quality
    ctx['business_evidence_quality_state'] = project_business_evidence_quality({'business_quality_expected': False})
    ctx['filing_context_only'] = [dict(ref_id='filing:segment', observation={'issuer': 'operating subsidiary'})]
    assessment = dict(risk_materiality=[], facets=[
        dict(facet='PROFIT_ENGINE', reason='사업부 수주가 이익 실현에 앞선다.', evidence_refs=['filing:segment']),
        dict(facet='CASH_AND_CAPITAL', reason='비용을 검토한다.', evidence_refs=['hidden:ref'])])
    ctx['business_assessment'] = pass_a_business_assessment(ctx, assessment)
    assert ctx['business_assessment']['facets'] == assessment['facets'][:1]
    internal = schema(ctx, args)
    branch = internal['properties']['classifications']['properties'][ticker]['anyOf'][0]['properties']
    assert branch['valuation_regime_tier']['const'] == 'UNRESOLVED'
    assert branch['archetype_context_refs']['items']['enum'] == ['filing:segment']
    output = synthetic_shape_probe(internal)
    output['classifications'][ticker]['archetype_context_refs'] = ['filing:segment']
    rows, receipt = materialize_future_pass_a(output, subjects=[ticker], subject_contexts={ticker: ctx})
    assert receipt['status'] == 'PASS', receipt
    assert rows[0]['archetype_context_refs'] == ['filing:segment']
    mutated = deepcopy(output)
    mutated['classifications'][ticker]['archetype_context_refs'] = ['hidden:ref']
    assert materialize_future_pass_a(mutated, subjects=[ticker], subject_contexts={ticker: ctx})[1]['status'] == 'FAIL'


def test_business_refs_do_not_change_overall_or_holder_authority():
    from test_m12ds_r3_policy import capability, ranges
    from scripts.m12cr_shadow_contract import _strict_object

    cap, *_ = capability(-20, prior=5, risk=True)
    structured = schemas.decision_schema(cap, ranges(), {})
    old = deepcopy(structured)
    assessment = inputs(True)[-1]['business_assessment']
    augmented = schemas.with_business_reason_refs(structured, assessment)
    for axis in ('overall', 'holder_axis', 'new_buyer_axis'):
        assert augmented['properties'][axis] == old['properties'][axis]
    raw = synthetic_shape_probe(augmented)
    raw['business_reason_refs'] = dict(overall=['filing:cash'], holder=['source:business'])
    row = schemas.normalize_decision(raw)
    assert row['business_reason_refs'] == raw['business_reason_refs']
    clean = _strict_object({})
    assert schemas.with_business_reason_refs(clean, dict(facets=[], risk_materiality=[])) == _strict_object({})


def test_b2_restricts_derived_rationale_when_one_original_is_hidden():
    from app.services import new_buyer_base_contract as base, new_buyer_request_owner as owner
    from app.services.unified_snapshot_contract import digest
    from tests.test_newbuyer_b2_v2 import inputs as b2_inputs

    args = b2_inputs(denied=['PER'])
    first = args['v1_request']
    safe, blocked = 'filing:cash', 'valuation:PER'
    assessment = dict(risk_materiality=[], facets=[
        dict(facet='CASH_AND_CAPITAL', reason='투자 부담이 남아 있다.', evidence_refs=[safe]),
        dict(facet='EARNINGS_QUALITY', reason='제외되는 해석.', evidence_refs=[safe, blocked])])
    first['subject']['economic_context'] = dict(
        observations=[dict(ref_id=r, kind='REPORTED_COMPARISON', observation={}) for r in (safe, blocked)],
        relationships=[], business_assessment=assessment, business_reason_refs=dict(overall=[safe], holder=[blocked]),
        classification=dict(archetype_context_refs=[blocked]))
    first['output_schema'] = base.output_schema(first['subject'])
    first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
    request = owner.build_request(**args)
    economic = owner.provider_payload(request, expected_request_sha256=request['request_sha256'])['input']['economic_context']
    assert economic['business_assessment']['facets'] == assessment['facets'][:1]
    assert economic['business_reason_refs'] == dict(overall=[safe], holder=[])
    assert 'archetype_context_refs' not in economic['classification']
