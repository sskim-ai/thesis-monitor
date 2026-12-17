"""Source-qualified method consideration, no fabricated prices or extra model call."""
import asyncio
from copy import deepcopy
import json

from jsonschema import Draft202012Validator
import pytest

from app.services import new_buyer_base_contract as base
from app.services import new_buyer_request_owner as b2
from app.services import valuation_method_owner as methods
from app.services.production_b2_execution import authorize_b2, execute_b2
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK, FY1
from app.services.vnext_execution_profile import SOL_HIGH_V1
from scripts.m12cs_r1_provider_schema import (
    project_provider_wire_schema, scan_provider_structured_output_schema,
)
from tests.test_newbuyer_b2_contract import instantiate
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_production_b2_execution import Transport
from tests.test_production_economic_methods import request_and_auth, selected_wire


def fixture(tmp_path, *, propose=False, explained=True):
    original, _, _ = request_and_auth(tmp_path, explained=explained)
    old = b2.semantic_input(original)['valuation_method_owner']
    review = ({'proposal': deepcopy(old['proposals'][0])} if propose else {'not_proposed': dict(
        reason_code='NOT_SUITABLE', rationale='장부자본이 사업의 경쟁력과 현금 창출력을 충분히 대표하지 못합니다.',
        evidence_refs=['business:p', 'business:n'])})
    bundle = methods.compile_review_bundle(old['inputs'], {BOOK: review}, accepted_b='accepted_b', context={})
    args = inputs(negative=True)
    frozen, subject = args['v1_request'], args['v1_request']['subject']
    subject['frozen_authority'] = {key: digest(key) for key in ('core', 'pass_a', 'accepted_b')}
    subject['frozen_authority']['context'] = digest({})
    subject['valuation_method_owner'] = bundle
    frozen['output_schema'] = base.output_schema(subject)
    frozen['request_sha256'] = digest({k: v for k, v in frozen.items() if k != 'request_sha256'})
    request = b2.build_request(**args, compact_wire=True)
    binding = dict(generation_id=subject['source_generation_id'], source_envelope_sha256=digest('source-envelope'),
        owner_sha256=digest('owner'), core_sha256=digest('core'), pass_a_sha256=digest('pass_a'),
        pass_b_sha256=digest('accepted_b'))
    return request, authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1), binding


def rejected_wire(request):
    from app.services.new_buyer_compact_output import split_branch
    branch = deepcopy(request['output_schema']['anyOf'][0])
    branch['properties'].pop('method_scenario_review')
    branch['required'].remove('method_scenario_review')
    row = instantiate(split_branch(branch)[0])
    row['method_scenario_review'] = dict(state='METHOD_REJECTED', candidate_id=None, boundary=None,
        rationale='공시 장부자본의 대표성 한계로 독립 시나리오를 선택하지 않습니다.', counterevidence_refs=[])
    return {'new_buyer_shadow': row}


def test_keyed_b_review_declines_without_empty_silent_array_or_forced_missing_fy1(tmp_path):
    req, _, _ = fixture(tmp_path)
    context = b2.semantic_input(req)
    bundle = context['valuation_method_owner']
    schema = methods.review_schema(bundle['inputs'])
    assert set(schema['properties']) == {BOOK}  # No FY1 estimate is invented from annual EPS/forwardPE.
    assert Draft202012Validator(schema).is_valid(bundle['raw_method_reviews'])
    assert not Draft202012Validator(schema).is_valid({})
    wire, _ = project_provider_wire_schema(dict(type='object', properties={'review': schema},
        required=['review'], additionalProperties=False))
    assert scan_provider_structured_output_schema(wire)['status'] == 'PASS'
    audit = {row['method_id']: row for row in context['valuation_method_catalog']['method_review_audit']}
    assert audit[FY1]['state'] == 'SOURCE_UNAVAILABLE' and audit[BOOK]['state'] == 'NOT_SUITABLE'
    assert not bundle['proposals'] and not bundle['catalog']['candidates']
    payload = b2.provider_payload(req, expected_request_sha256=req['request_sha256'])
    assert payload['input']['valuation_method_catalog']['method_review_audit'] == list(audit.values())
    assert 'valuation_method_owner' not in payload['input']
    assert methods.B2_REVIEW_PROMPT in payload['prompt']


def test_no_proposal_flows_through_real_b2_validator_and_renderer_with_reason(tmp_path):
    from app.services.detailed_stock_message_v2 import _method_scenario_row
    req, auth, binding = fixture(tmp_path)
    wire = rejected_wire(req)
    transport = Transport([json.dumps(wire, ensure_ascii=False).encode()])
    accepted = asyncio.run(execute_b2(req, auth, current_binding=binding, transport=transport,
        directory=tmp_path/'b2-declined'))
    value = methods.projection(b2.semantic_input(req), accepted['output']['new_buyer_shadow'])
    assert value['prices'] is None and value['preferred_value'] is None and not value['action_authority']
    assert methods.numeric_registry(value) == []
    row = _method_scenario_row(b2.semantic_input(req), accepted['output']['new_buyer_shadow'])
    assert '장부자본의 대표성 한계' in row.text and '방법 부적합' in row.text
    assert 'FY1 EPS: 이 방법에 적격인 주당 분모 미확보' in row.text
    assert set(row.source_fact_ids) == {'business:p', 'business:n'}
    assert len(transport.calls) == 1


@pytest.mark.parametrize('state', ['CONDITIONAL_PREFERRED', 'VALUE_RANGE_ONLY'])
def test_existing_numeric_owner_controls_scenario_and_assumption_display(tmp_path, state):
    from app.services.detailed_stock_message_v2 import _method_scenario_row
    req, auth, binding = fixture(tmp_path, propose=True)
    transport = Transport([json.dumps(selected_wire(req, state), ensure_ascii=False).encode()])
    accepted = asyncio.run(execute_b2(req, auth, current_binding=binding, transport=transport,
        directory=tmp_path/'b2-proposed'))
    output = accepted['output']['new_buyer_shadow']
    value = methods.projection(b2.semantic_input(req), output)
    assert value['prices'] == {'low': 3.2, 'base': 4.0, 'high': 4.8}
    assert value['preferred_value'] == (3.2 if state == 'CONDITIONAL_PREFERRED' else None)
    assert value['method_review_audit'][1]['state'] == 'PROPOSAL_COMPILED'
    text = '\n'.join(methods.presentation_lines(value))
    assert '모델 가정(하단)' in text and '요구수익률 12.00%' in text and '지속 ROE 10.00%' in text
    assert '주당 기준값:' in text and '가정별 산출값:' in text
    registry = methods.numeric_registry(value)
    # The 13 method entries remain. The later reinvestment display also
    # registers both base-case diagnostics against those existing keys.
    derived = [r for r in registry if r.get('interpretation') == 'STEADY_STATE_ASSUMPTION_DIAGNOSTIC_ONLY']
    original_keys = {r['key'] for r in registry if r not in derived}
    assert len(original_keys) == 13
    assert {r['field'] for r in derived} == {'implied_retention_pct', 'implied_payout_pct'}
    assert all(set(r['input_registry_keys']) <= original_keys and r['action_authority'] is False for r in derived)
    assert len(registry) == len({r['key'] for r in registry}) == 15
    assert sum(r['value_kind'] == 'MODEL_ASSUMPTION' for r in registry) == 9
    row = _method_scenario_row(b2.semantic_input(req), output)
    assert len(row.numeric_registry_keys) == len(registry) and len(transport.calls) == 1


def test_reasoned_decline_cannot_reintroduce_source_use_restricted_claims(tmp_path):
    req, _, _ = fixture(tmp_path)
    context = deepcopy(b2.semantic_input(req))
    context['business_context'] = [r for r in context['business_context'] if r['claim_ref'] != 'business:n']
    methods.attach_semantic(context, context['valuation_method_owner'])
    audit = context['valuation_method_catalog']['method_review_audit'][1]
    assert audit['state'] == 'REVIEW_SOURCE_RESTRICTED' and 'rationale' not in audit
    methods.verify_semantic(context)


def test_generated_economic_assessment_refs_include_their_statement_and_no_false_history_gap(tmp_path):
    req, _, _ = fixture(tmp_path)
    owned = deepcopy(b2.semantic_input(req)['valuation_method_owner']['inputs'])
    owned.pop('receipt_sha256')
    owned['business_descriptions'].append(dict(ref_id='economic-assessment:test', role='BUSINESS_CONTEXT',
        source_refs=['source:cash'], statement='영업현금 전환이 회계이익을 뒷받침합니다.'))
    owned['receipt_sha256'] = digest(owned)
    wire = methods.model_inputs(owned)
    row = next(r for r in wire['evidence'] if r['ref_id'] == 'economic-assessment:test')
    assert row['statement'] == '영업현금 전환이 회계이익을 뒷받침합니다.'
    assert all(row['source_state'] == 'SEPARATE_HISTORICAL_REVIEW'
               for row in wire['methods'] if row['state'] == 'EXISTING_METHOD')


def test_review_projection_tamper_and_denominator_invention_are_rejected(tmp_path):
    req, _, _ = fixture(tmp_path)
    original = b2.semantic_input(req)['valuation_method_owner']
    changed = deepcopy(original)
    changed['method_review_audit'][1]['state'] = 'PROPOSAL_COMPILED'
    changed.pop('receipt_sha256')
    changed['receipt_sha256'] = digest(changed)
    with pytest.raises(ValueError, match='review_projection_changed'):
        methods.verify_bundle(changed)
    reviews = {FY1: {'not_proposed': dict(reason_code='NOT_SUITABLE', rationale='임의 EPS', evidence_refs=[])}}
    assert not Draft202012Validator(methods.review_schema(original['inputs'])).is_valid(reviews)


def test_legacy_bundle_and_presentation_remain_unchanged(tmp_path):
    request, _, _ = request_and_auth(tmp_path)
    old = b2.semantic_input(request)['valuation_method_owner']
    assert 'method_review_version' not in old
    methods.verify_bundle(old)
    selected = methods.projection(b2.semantic_input(request), selected_wire(request)['new_buyer_shadow'])
    assert len(methods.numeric_registry(selected)) == 3
    assert all('모델 가정(하단)' not in row for row in methods.presentation_lines(selected))


def test_source_unavailable_methods_need_no_model_claim_or_price(tmp_path):
    from app.services.valuation_method_scenarios import Subject, method_registry
    req, _, _ = fixture(tmp_path)
    owned = deepcopy(b2.semantic_input(req)['valuation_method_owner']['inputs'])
    owned.pop('receipt_sha256')
    owned.update(denominators=[], current_prices={})
    owned['methods'] = method_registry(Subject.model_validate(owned['subject']), [], history_status={})
    owned['receipt_sha256'] = digest(owned)
    assert methods.review_schema(owned)['required'] == []
    bundle = methods.compile_review_bundle(owned, {}, accepted_b={}, context={})
    methods.verify_bundle(bundle)
    assert all(row['state'] == 'SOURCE_UNAVAILABLE' for row in bundle['method_review_audit'])
    assert bundle['proposals'] == [] and bundle['catalog']['candidates'] == []


def test_bad_method_economics_isolated_to_method_keeps_original_b_review(tmp_path):
    req, _, _ = fixture(tmp_path, propose=True)
    bundle = b2.semantic_input(req)['valuation_method_owner']
    original = deepcopy(bundle['raw_method_reviews'])
    original[BOOK]['proposal']['scenarios']['low']['required_return'] = .02
    rebuilt = methods.compile_review_bundle(bundle['inputs'], original, accepted_b={}, context={})
    assert rebuilt['raw_method_reviews'] == original
    assert rebuilt['catalog']['candidates'] == []
    assert rebuilt['method_review_audit'][1] == dict(method_id=BOOK, state='PROPOSAL_EXCLUDED',
        reasons=['valuation_economic_assumptions_incompatible'])
    methods.verify_bundle(rebuilt)


def test_canonical_b_acceptance_removes_auxiliary_review_and_seals_it_separately(tmp_path, monkeypatch):
    from app.services import canonical_monitoring_domain as domain
    req, _, _ = fixture(tmp_path)
    bound = b2.semantic_input(req)['valuation_method_owner']
    ticker = bound['ticker']
    raw = {'decisions': {ticker: {'tactical_choice': 'UNCHANGED',
                                 'valuation_method_reviews': bound['raw_method_reviews']}}}
    untouched = deepcopy(raw)
    session = domain.CanonicalMonitoringDomain()
    session.prepared = {ticker: {'mode': 'EVIDENCE_BASED'}}
    session.cores = session.chains = session.catalogs = session.arows = {ticker: {}}
    session.subjects = {ticker: {'decision_evidence': {}}}
    session.caps = {ticker: {}}
    session.ranges = session.entries = {ticker: {}}
    session.bctx = {ticker: {'valuation_method_inputs': methods.model_inputs(bound['inputs'])}}
    session.valuation_method_inputs = {ticker: bound['inputs']}
    session.brows = {}
    session.invoke = lambda *args: (raw, tmp_path)
    session.valuation_context = lambda *args: None
    session.receipt = lambda *args: None
    monkeypatch.setattr(domain.c.policy, 'axis_capability', lambda *args: {})
    accepted = {'tactical_choice': 'UNCHANGED'}

    def validate(decision, **kwargs):
        assert decision == accepted
        return deepcopy(decision), {'status': 'PASS'}

    monkeypatch.setattr(domain.c, 'validate_decision', validate)
    monkeypatch.setattr(domain, 'materialize_ranges', lambda *args: {})
    session.pass_b({'subjects': [ticker]}, {})
    bundle = session.valuation_method_bundles[ticker]
    methods.verify_bundle(bundle, authority={'accepted_b': digest(accepted), 'context': digest(session.bctx[ticker])})
    assert bundle['raw_method_reviews'] == bound['raw_method_reviews']
    assert session.brows[ticker] == accepted and raw == untouched
    assert json.loads((tmp_path/(ticker + '-valuation-method-owner.json')).read_text()) == bundle


def test_two_method_review_survives_sorted_json_persistence(tmp_path):
    from app.services.valuation_method_scenarios import Denominator, Subject, method_registry
    req, _, _ = fixture(tmp_path, propose=True)
    old = b2.semantic_input(req)['valuation_method_owner']
    owned = deepcopy(old['inputs'])
    owned.pop('receipt_sha256')
    forecast = dict(owned['denominators'][0], ref_id='synthetic-qualified-estimate', kind='FY1_EPS',
        origin='REPORTED_ESTIMATE', unit='CURRENCY_PER_CURRENT_TRADED_SHARE', period='2027E')
    owned['denominators'].append(forecast)
    owned['methods'] = method_registry(Subject.model_validate(owned['subject']),
        [Denominator.model_validate(row) for row in owned['denominators']], history_status={})
    owned['receipt_sha256'] = digest(owned)
    fy1 = deepcopy(old['proposals'][0])
    fy1.update(method_id=FY1, denominator_ref=forecast['ref_id'], period=forecast['period'])
    for boundary, fraction in zip(('low', 'base', 'high'), (.4, .5, .6), strict=True):
        fy1['scenarios'][boundary].pop('sustainable_roe')
        fy1['scenarios'][boundary]['payout_fraction'] = fraction
    raw = {FY1: {'proposal': fy1}, BOOK: old['raw_method_reviews'][BOOK]}
    bundle = methods.compile_review_bundle(owned, raw, accepted_b={}, context={})
    assert len(bundle['catalog']['candidates']) == 2
    stored = json.loads(json.dumps(bundle, sort_keys=True))
    assert list(raw) != list(stored['raw_method_reviews'])
    methods.verify_bundle(stored)
