"""Fictional inputs, real numeric/B/B2 owners; no network or model dispatch."""
from copy import deepcopy
import json
import socket
import sqlite3
from types import SimpleNamespace

import pytest

from app.services import integrated_investment_decision as integrated
from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as b2
from app.services import valuation_method_owner as methods
from app.services.integrated_valuation_policy import CURRENT_ONLY
from app.services.model_subject_partition import ResponseValidationError
from app.services.provider_valuation_calibration_context import require_direction_isolation
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK, FY1
from scripts.kis_eps_wire_calibration import sealed
from tests.test_official_current_multiple_binding import source_view
from tests.test_newbuyer_b2_v2 import inputs as buyer_inputs
from tests.test_m12ds_r3_policy import source as policy_source, bind as bind_policy


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('integrated investment tests forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def business_fixture(tmp_path):
    security = dict(ticker='SYN_A', canonical_company_id='EX', canonical_security_id='security-A',
        company_name='Example Inc.', exchange='NASDAQ', security_type='common_stock',
        issuer_type='domestic_us', cik='42', corp_code=None, country='US')
    view = source_view(tmp_path/'source', metric='PBR', security=security, run_id='fictional-generation')
    observations = [dict(ref_id='filing:profit', observation=dict(classification='REPORTED_RESULT',
        description='사업 수익이 개선되었다.')), dict(ref_id='filing:investment', observation=dict(
        classification='REPORTED_RESULT', description='투자 회수의 불확실성이 남아 있다.'))]
    session = SimpleNamespace(source_gen='fictional-generation', market='us',
        source={}, fresh_stocks={'SYN_A': dict(valuation_view=view.model_dump(mode='json'),
                                             preopen_source={'security': security})},
        prepared={'SYN_A': {'core_input': {'economic_context': {'observations': observations}}}},
        projected={'us': {'packet': {'assessment_date': '2026-02-09'}}},
        valuation_context=lambda t: dict(security_id=view.security_id, run_id=view.run_id),
        integrated_valuation_inputs={}, integrated_valuation_reviews={})
    return session, observations


def business_proposal(inputs, *, bad_math=False):
    denominator, = inputs['denominators']
    refs = [row['ref_id'] for row in inputs['evidence']]
    scenarios = {name: dict(unit='DECIMAL_FRACTION', required_return=.12,
        sustainable_growth=.13 if bad_math else .02, sustainable_roe=value)
        for name, value in zip(('low', 'base', 'high'), (.10, .12, .14))}
    return {BOOK: {'proposal': dict(method_id=BOOK, denominator_ref=denominator['ref_id'],
        period=denominator['period'], basis='ECONOMIC_MECHANISM', scenarios=scenarios,
        basis_refs=[], driver_refs=refs[:1], counterevidence_refs=refs[1:],
        rationale='수익 지속성과 투자 회수의 불확실성을 함께 검토한다.',
        invalidators=['보고된 수익의 지속 근거가 훼손되면 재검토한다.'])}}


def test_price_blind_assumptions_keep_owned_denominator_and_original_business(tmp_path):
    session, observations = business_fixture(tmp_path)
    before = deepcopy(session.fresh_stocks)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    visible = prepared['model_context']
    require_direction_isolation(visible)
    assert visible['denominators'][0]['value'] == 4.0
    assert {row['method_id'] for row in visible['methods']} == {'FY1_EPS_MULTIPLE', BOOK}
    assert [row['observation'] for row in visible['evidence']] == observations
    for forbidden in ('current_prices', 'chart_reference', 'valuation_context', 'history', 'quote'):
        assert forbidden not in json.dumps(visible)
    assert session.fresh_stocks == before and not session.integrated_valuation_inputs


def test_forward_eps_alias_preserves_owner_and_passes_unchanged_business_isolation():
    from app.services.integrated_business_core import require_business_input_isolation
    from app.services.kr_forward_valuation_context import calibration_context
    from scripts.m12cs_r1_provider_schema import project_provider_wire_schema
    from tests.test_kr_forward_valuation_integration import view
    forward = view()
    ticker, native = forward.native.ticker, forward.native
    security = dict(ticker=ticker, canonical_security_id=native.security_id,
        canonical_company_id='fictional-issuer', security_type='common_stock')
    source = dict(valuation_view=native.model_dump(mode='json'), preopen_source={'security': security})
    session = SimpleNamespace(source_gen=native.run_id, market='kr',
        source={'forward_views': {ticker: forward.model_dump(mode='json')}}, fresh_stocks={ticker: source},
        prepared={ticker: {'core_input': {'economic_context': {'observations': []}}}},
        projected={'kr': {'packet': {'assessment_date': forward.as_of.date().isoformat()}}},
        valuation_context=lambda _: calibration_context(forward),
        integrated_valuation_inputs={}, integrated_valuation_reviews={})
    before = deepcopy(source)
    prepared = integrated.prepare_business_valuation(session, ticker)
    require_business_input_isolation(prepared['model_context'])
    require_direction_isolation(prepared['schema'])
    wire, _ = project_provider_wire_schema(prepared['schema'])
    require_direction_isolation(wire)
    assert 'kr-forward-valuation:' not in json.dumps([prepared['model_context'], wire])
    denominator, = prepared['inputs']['denominators']
    original = prepared['inputs']['business_denominator_aliases'][denominator['ref_id']]
    assert original['ref_id'].startswith('kr-forward-valuation:')
    assert denominator == dict(original, ref_id='business-denominator:' + digest(original))
    assert original['evidence_refs'] == denominator['evidence_refs']
    assert denominator['owner_receipt_sha256'] == forward.kis['eps']['receipt_sha256']
    assert source == before
    session.integrated_valuation_inputs[ticker] = prepared['inputs']
    declined = {FY1: {'not_proposed': dict(reason_code='INSUFFICIENT_EVIDENCE',
        rationale='대표 이익과 재투자 보상의 근거가 부족하다.', evidence_refs=[denominator['ref_id']])}}
    staged = integrated.validate_business_valuation(session, ticker, declined, core_output_sha256=digest('core'))
    assert not staged['catalog']['candidates']
    altered = deepcopy(prepared['inputs'])
    altered['denominators'][0]['value'] = 400.
    session.integrated_valuation_inputs[ticker] = sealed({k: v for k, v in altered.items() if k != 'receipt_sha256'})
    with pytest.raises(ValueError, match='denominator_alias_changed'):
        integrated.validate_business_valuation(session, ticker, declined, core_output_sha256=digest('core'))


def test_business_assumptions_are_calculated_before_actual_investment_judgment(tmp_path):
    session, _ = business_fixture(tmp_path)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    session.integrated_valuation_inputs['SYN_A'] = prepared['inputs']
    raw = business_proposal(prepared['inputs'])
    staged = integrated.validate_business_valuation(session, 'SYN_A', raw,
        core_output_sha256=digest('fictional-core'))
    assert staged['accepted_b_present'] is False and 'accepted_b_sha256' not in staged
    assert staged['catalog']['candidates'][0]['calculation']['prices'] == dict(low=3.2, base=4.0, high=4.8)
    session.integrated_valuation_reviews['SYN_A'] = staged
    selected = integrated._bind_method_bundle(session, 'SYN_A', {'actual': 'accepted decision'}, {'actual': 'context'})
    assert selected['catalog'] == staged['catalog']
    assert selected['accepted_b_sha256'] == digest({'actual': 'accepted decision'})
    assert staged['raw_reviews'] == raw
    methods.verify_bundle(selected)


def test_bad_assumptions_exclude_only_the_method_and_never_invent_price(tmp_path):
    session, _ = business_fixture(tmp_path)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    session.integrated_valuation_inputs['SYN_A'] = prepared['inputs']
    raw = business_proposal(prepared['inputs'], bad_math=True)
    staged = integrated.validate_business_valuation(session, 'SYN_A', raw,
        core_output_sha256=digest('fictional-core'))
    assert not staged['catalog']['candidates']
    assert staged['catalog']['excluded'][0]['reason'] == 'valuation_economic_assumptions_incompatible'
    assert staged['raw_reviews'] == raw


def test_calculation_drift_and_unowned_assumption_refs_cannot_be_accepted(tmp_path):
    session, _ = business_fixture(tmp_path)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    session.integrated_valuation_inputs['SYN_A'] = prepared['inputs']
    raw = business_proposal(prepared['inputs'])
    raw[BOOK]['proposal']['denominator_ref'] = 'invented-denominator'
    with pytest.raises(ResponseValidationError, match='valuation_output_shape'):
        integrated.validate_business_valuation(session, 'SYN_A', raw, core_output_sha256=digest('core'))
    raw = business_proposal(prepared['inputs'])
    staged = integrated.validate_business_valuation(session, 'SYN_A', raw, core_output_sha256=digest('core'))
    staged['catalog']['candidates'][0]['calculation']['prices']['base'] = 400.
    session.integrated_valuation_reviews['SYN_A'] = sealed({k: v for k, v in staged.items() if k != 'receipt_sha256'})
    with pytest.raises(ValueError, match='predecision_calculation_drift'):
        integrated._bind_method_bundle(session, 'SYN_A', {}, {})


def test_business_source_refs_survive_only_while_original_observations_remain_visible(tmp_path):
    session, observations = business_fixture(tmp_path)
    prepared = integrated.prepare_business_valuation(session, 'SYN_A')
    inputs = prepared['inputs']
    bundle = methods.compile_review_bundle(inputs, business_proposal(inputs), accepted_b='B', context={})
    arguments = buyer_inputs(legacy=False)
    first = arguments['v1_request']
    subject = first['subject']
    subject.update(frozen_authority=dict(core=digest('core'), pass_a=digest('A'),
        accepted_b=digest('B'), context=digest({})), valuation_method_owner=bundle,
        economic_context=dict(observations=observations, relationships=[]))
    first['output_schema'] = base.output_schema(subject)
    first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
    request = b2.build_request(**arguments, compact_wire=True)
    semantic = b2.semantic_input(request)
    assert len(semantic['valuation_method_catalog']['candidates']) == 1
    restricted = deepcopy(semantic)
    restricted['economic_context']['observations'] = observations[:1]
    methods.attach_semantic(restricted, bundle)
    assert not restricted['valuation_method_catalog']['candidates']
    assert restricted['valuation_method_catalog']['excluded'][0]['reason'] == 'valuation_method_evidence_not_owned'


def decision_fixture(monkeypatch, *, risk=False):
    # The source-view adapter is isolated here; actual B policy, current-value
    # coverage, B2 semantics, compact expansion and derived readback all execute.
    ticker = 'SYN_A'
    rows, authority = policy_source(-20 if risk else 20, prior=5)
    policy = integrated.domain.c.policy
    observed = next(iter(policy.observations(rows, authority).values()))
    core = policy.materialize_core(ticker, {'claims': [dict(effect=observed['effect'],
        text='사업의 관측 사실을 비교한다.', evidence_refs=[observed['source_ref']],
        observation_ids=[observed['observation_id']],
        materiality='ACTIVE_MATERIAL_RISK' if risk else 'CONTEXT_ONLY')]}, rows, authority)
    chain, catalog = bind_policy(core, rows)
    cap = policy.axis_capability(core, chain, catalog, rows)
    source_gen = 'fictional-generation'
    session = SimpleNamespace(source_gen=source_gen, market='us',
        cores={ticker: core}, chains={ticker: chain}, catalogs={ticker: catalog},
        subjects={ticker: {'decision_evidence': rows}}, integrated_valuation_reviews={},
        valuation_context=lambda t: None)
    session.arows = {ticker: dict(ticker=ticker, archetype='UNRESOLVED',
        archetype_confidence='LOW', valuation_regime_tier='UNRESOLVED',
        classification_summary='사업 변화와 불확실성을 함께 검토한다.',
        archetype_rationale='대표 사업 구조의 추가 근거가 필요하다.',
        tier_rationale='가치 구간에 적용할 분류 근거가 부족하다.',
        archetype_supporting_claim_refs=[], tier_supporting_claim_refs=[],
        archetype_context_refs=[])}
    ranges = dict(fundamental_valid=False, compensating_discount=False, option={},
        fundamental_entry_status='FUNDAMENTAL_RANGE_UNRESOLVED', fundamental_entry_confidence='UNRESOLVED')
    entries = dict(tactical_candidates=[])
    schema = integrated.domain.c.decision_schema('EVIDENCE_BASED', cap, ranges, entries, {})
    ctx = dict(ticker=ticker, economic_context=dict(observations=[], relationships=[]),
        valuation_history_policy=CURRENT_ONLY)
    prepared = dict(context=ctx, schema=schema, capability=cap, ranges=ranges, entries=entries)
    monkeypatch.setattr(integrated, 'prepare_decision_context', lambda *args: deepcopy(prepared))

    def buyer_request(session, ticker, accepted, context, bundle):
        arguments = buyer_inputs(risk=risk, positive=not risk, negative=risk, legacy=False,
            overall=accepted['overall_direction'])
        first = arguments['v1_request']
        subject = first['subject']
        subject['capability'] = deepcopy(cap)
        subject['frozen_business_claims'] = deepcopy(core['atomic_claims'])
        subject['frozen_authority'] = dict(core=digest(core), pass_a=digest(session.arows[ticker]),
            accepted_b=digest(accepted), context=digest(context))
        subject['economic_context'] = deepcopy(context['economic_context'])
        subject['valuation_history_policy'] = CURRENT_ONLY
        first['output_schema'] = base.output_schema(subject)
        first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
        return b2.build_request(**arguments, compact_wire=True, valuation_history_policy=CURRENT_ONLY)

    monkeypatch.setattr(integrated, '_buyer_request', buyer_request)
    return session, ticker


@pytest.mark.parametrize('risk', [False, True])
def test_same_response_company_and_newbuyer_are_checked_together(monkeypatch, risk):
    session, ticker = decision_fixture(monkeypatch, risk=risk)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    assert 'Legacy confidence/quality prose is intentionally absent' not in request['prompt']
    assert 'FINAL ECONOMIC NEW BUYER — new_buyer_shadow only' in request['prompt']
    assert 'quality has no global NewBuyer veto' in request['prompt']
    result = integrated.accept(session, ticker, raw, request)
    assert result['receipt']['separate_b2_model_call'] is False
    assert result['b2_accepted']['execution_origin'] == 'INTEGRATED_ANALYSIS_V1'
    assert integrated.verify_derivation(raw, request, result)['status'] == 'PASS'
    assert ('authorization' not in result and 'transport_receipt' not in result)
    if risk:
        assert result['b_row']['new_buyer'] == 'AVOID'
        assert result['b2_accepted']['output']['new_buyer_shadow']['new_buyer'] == 'AVOID'


def test_another_response_or_rebound_request_cannot_reuse_the_derived_view(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    result = integrated.accept(session, ticker, raw, request)
    raw['decision']['overall']['overall_reason'] += ' 다른 판단.'
    with pytest.raises(ValueError, match='derivation_mismatch'):
        integrated.verify_derivation(raw, request, result)


def test_wrong_selected_branch_is_a_subject_failure_not_a_new_call(monkeypatch):
    session, ticker = decision_fixture(monkeypatch, risk=True)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    raw['new_buyer_shadow']['new_buyer'] = 'ATTRACTIVE'
    with pytest.raises(ResponseValidationError, match='output_shape'):
        integrated.accept(session, ticker, raw, request)


def test_current_policy_requires_explicit_input_binding_and_preserves_legacy():
    arguments = buyer_inputs(legacy=False)
    legacy = b2.build_request(**arguments, compact_wire=True)
    with pytest.raises(ValueError, match='valuation_policy_binding'):
        b2.build_request(**arguments, compact_wire=True, valuation_history_policy=CURRENT_ONLY)
    assert 'valuation_history_policy' not in b2.semantic_input(legacy)
    first = arguments['v1_request']
    first['subject']['valuation_history_policy'] = CURRENT_ONLY
    first['output_schema'] = base.output_schema(first['subject'])
    first['request_sha256'] = digest({k: v for k, v in first.items() if k != 'request_sha256'})
    current = b2.build_request(**arguments, compact_wire=True, valuation_history_policy=CURRENT_ONLY)
    assert b2.semantic_input(current)['qualified_usable_valuation_facts'] == b2.semantic_input(legacy)['qualified_usable_valuation_facts']
    assert b2.semantic_input(current)['valuation_evaluability'] == b2.semantic_input(legacy)['valuation_evaluability']


def test_exact_context_sharing_preserves_all_original_semantics_and_opposing_evidence():
    from app.services.model_input_projection import project_context
    observations = [dict(ref_id='source:business:'+str(index),
        text='같은 원본 사업 근거이며 수익과 현금의 불확실성을 함께 검토한다.'*4)
        for index in range(4)]
    context = dict(ticker='SYN_A', economic_context={'observations': observations},
        other_evidence={'counterargument': '투자 증가가 대표 이익으로 회수되는지는 미확인이다.'},
        source_evidence_binding={'source_hash': 'f'*64})
    shared = {'business/context~source': {'observations': deepcopy(observations)}}
    projected, audit = integrated._shared_company_context(context, shared)
    expected, _ = project_context('B', {'SYN_A': context})
    assert integrated._restore_shared_context(projected, shared) == expected['SYN_A']
    assert projected['economic_context'] == {'same_integrated_input_path': '/business~1context~0source'}
    assert projected['other_evidence'] == context['other_evidence']
    assert audit['exact_references']['/economic_context']['value_sha256'] == digest(context['economic_context'])
    assert len(json.dumps(projected)) < len(json.dumps(expected['SYN_A']))
    assert context['source_evidence_binding']['source_hash'] == 'f'*64


def test_calibration_scope_violation_is_a_subject_error_and_source_mismatch_is_fatal(monkeypatch):
    from app.services import provider_valuation_calibration_context as calibration
    session, ticker = decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    session.valuation_context = lambda _: {'present': True}
    def bad_output(*args, **kwargs):
        raise ValueError('valuation_overall_reason_scope')
    monkeypatch.setattr(calibration, 'validate_calibration_output', bad_output)
    with pytest.raises(ResponseValidationError, match='valuation_overall_reason_scope'):
        integrated.accept(session, ticker, raw, request)
    def bad_source(*args, **kwargs):
        raise ValueError('source_identity_changed')
    monkeypatch.setattr(calibration, 'validate_calibration_output', bad_source)
    with pytest.raises(ValueError, match='source_identity_changed'):
        integrated.accept(session, ticker, raw, request)


def test_policy_fail_receipt_cannot_silently_become_an_accepted_decision(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    request = integrated.build(session, ticker)
    raw = integrated._schema_sample(request['schema'])
    from app.services.model_subject_partition import B_POLICY_OUTPUT_ERRORS
    error = sorted(B_POLICY_OUTPUT_ERRORS)[0]
    monkeypatch.setattr(integrated.domain.c, 'validate_decision',
        lambda *args, **kwargs: ({}, dict(status='FAIL', errors=[error])))
    with pytest.raises(ResponseValidationError, match=error):
        integrated.accept(session, ticker, raw, request)


def test_buyer_template_cannot_borrow_another_core_or_accepted_decision(monkeypatch):
    session, ticker = decision_fixture(monkeypatch)
    original = integrated._buyer_request
    def substituted(*args, **kwargs):
        request = original(*args, **kwargs)
        # A rehashed transport envelope cannot make a different company judgment
        # the authority of this combined response.
        b2.semantic_input(request)['authority_digests']['accepted_b'] = digest('other company decision')
        return request
    monkeypatch.setattr(integrated, '_buyer_request', substituted)
    with pytest.raises(ValueError, match='buyer_subject_binding'):
        integrated.build(session, ticker)
