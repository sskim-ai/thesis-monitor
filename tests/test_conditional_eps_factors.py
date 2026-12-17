"""Conditional EPS levels belong to the existing valuation proposal, never to Source."""
from copy import deepcopy
from datetime import date
import json

from jsonschema import Draft202012Validator
from pydantic import ValidationError
import pytest

from app.services import integrated_investment_decision as decision, valuation_method_owner as owner
from app.services.economic_review_context import multiple_stress
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import (
    BOOK, FY1, EARNINGS, Proposal, Subject, compile_method_catalog, proposal_schema)
from scripts.m12cs_r1_provider_schema import project_provider_wire_schema
from tests.test_multi_source_valuation_owner import (
    admitted_view, integrated_session, proposals_for, selection_for)
from tests.test_valuation_method_scenarios import denominator, evidence, proposal


FACTORS = dict(low=0.5, base=0.8, high=1.0, rationale='현금전환과 마진 지속성에 따라 이익 기여도가 달라진다.')


def fresh(provider='finnhub'):
    view, security, _ = admitted_view(provider)
    session = integrated_session(view, security)
    session.multi_source_valuation = True
    prepared = decision.prepare_business_valuation(session, view.ticker)
    session.integrated_valuation_inputs[view.ticker] = prepared['inputs']
    raw = proposals_for(prepared['inputs'])
    raw[EARNINGS]['proposal']['eps_factors'] = deepcopy(FACTORS)
    return session, view.ticker, prepared, raw


def staged_case():
    session, ticker, prepared, raw = fresh()
    inputs = prepared['inputs']
    original = deepcopy(inputs)
    wire, _ = project_provider_wire_schema(prepared['schema'])
    assert Draft202012Validator(wire).is_valid(raw)
    assert 'eps_factors' in prepared['prompt']
    staged = decision.validate_business_valuation(session, ticker, raw, core_output_sha256=digest('synthetic'))
    session.integrated_valuation_reviews = {ticker: staged}
    bundle = decision._bind_method_bundle(session, ticker, {}, {})
    assert inputs == original
    sem = dict(ticker=ticker, security_id=inputs['subject']['security_id'], source_generation=session.source_gen,
        authority_digests=dict(accepted_b=digest({}), context=digest({})),
        economic_context=session.prepared[ticker]['core_input']['economic_context'], typed_current_blockers=[],
        prompt_version='synthetic', schema_version='synthetic')
    owner.attach_semantic(sem, bundle)
    return sem


def test_conditional_earnings_survive_b2_projection_with_quote_unavailable_and_cold_read():
    sem = staged_case()
    selection = selection_for(sem)
    value = owner.accept_selection(selection, sem)
    candidate = value['candidate']
    assert candidate['denominator']['value'] == 5.5
    assert candidate['calculation']['conditional_eps'] == dict(low=2.75, base=4.4, high=5.5)
    assert value['prices'] == dict(low=27.5, base=52.8, high=77.0)
    assert value['preferred_value'] == 52.8 and not value['action_authority']
    assert value['comparison']['state'] == 'CURRENT_PRICE_COMPARISON_UNAVAILABLE'
    assert value['comparison']['entry_condition_met'] is None and not candidate['price_target_authorized']
    assert owner.accept_selection(selection, json.loads(json.dumps(sem, sort_keys=True))) == value
    text = '\n'.join(owner.presentation_lines(value, explain_outcome=True))
    assert '조건부 EPS' in text and '현재가 비교 보류' in text and FACTORS['rationale'] in text
    registry = owner.numeric_registry(value)
    assert {x['value'] for x in registry if ':calculation.conditional_eps.' in x['key']} == {2.75,4.4,5.5}
    assert {x['value'] for x in registry if ':assumptions.eps_factors.' in x['key']} == {0.5,0.8,1.0}
    candidate['assumptions']['eps_factors']['low'] = .01
    assert owner.accept_selection(selection, sem)['candidate']['assumptions']['eps_factors']['low'] == .5
    sem['valuation_method_catalog']['candidates'][-1]['calculation']['prices']['low'] = 0
    with pytest.raises(ValueError, match='visible_catalog_changed'):
        owner.accept_selection(selection, sem)


def test_legacy_wire_and_fixed_proposals_do_not_require_factors():
    _, _, prepared, raw = fresh()
    fields = {k:v for k,v in prepared['inputs'].items() if k not in ('receipt_sha256','eps_factor_version')}
    previous = owner._seal(fields)
    old = Draft202012Validator(owner.review_schema(previous))
    assert not old.is_valid(raw)
    raw[EARNINGS]['proposal'].pop('eps_factors')
    assert old.is_valid(raw) and Draft202012Validator(prepared['schema']).is_valid(raw)
    def catalog(inputs):
        return owner.compile_review_bundle(inputs, raw, accepted_b=None, context=None)['catalog']
    assert catalog(previous) == catalog(prepared['inputs'])


@pytest.mark.parametrize('case', ['wrong_method','unspecified','sensitivity','partial','nonpositive','bool','empty'])
def test_wire_refuses_incompatible_factors(case):
    _, _, prepared, raw = fresh('kiwoom' if case == 'unspecified' else 'finnhub')
    p = raw[EARNINGS]['proposal']
    if case == 'wrong_method':
        raw[BOOK]['proposal']['eps_factors'] = p.pop('eps_factors')
    if case == 'sensitivity':
        p['basis'] = 'ARBITRARY_SENSITIVITY'
        p.pop('boundary_rationales')
    if case == 'partial':
        del p['eps_factors']['high']
    if case == 'nonpositive':
        p['eps_factors']['low'] = 0
    if case == 'bool':
        p['eps_factors']['base'] = True
    if case == 'empty':
        p['eps_factors']['rationale'] = ''
    assert not Draft202012Validator(prepared['schema']).is_valid(raw)


@pytest.mark.parametrize('fault,reason', [
    ('reversed','valuation_scenario_order_mismatch'), ('unowned','valuation_method_evidence_not_owned'),
    ('blank','valuation_eps_factor_explanation_missing'), ('overflow','valuation_scenario_arithmetic_unrepresentable')])
def test_bad_case_does_not_discard_independent_book_method(fault, reason):
    session, ticker, _, raw = fresh()
    p = raw[EARNINGS]['proposal']
    if fault == 'reversed': p['eps_factors']['low'] = 2.
    if fault == 'unowned': p['driver_refs'] = ['unowned']
    if fault == 'blank': p['eps_factors']['rationale'] = ' '
    if fault == 'overflow': p['eps_factors']['high'] = 1.e308
    result = decision.validate_business_valuation(session,ticker,raw,core_output_sha256=digest('synthetic'))
    assert [r['method_id'] for r in result['catalog']['candidates']] == [BOOK]
    assert result['catalog']['excluded'][0]['reason'] == reason


def test_fy1_stress_is_relative_to_unchanged_source_eps_and_not_conditional_eps():
    sub = Subject(ticker='EXAMPLE', security_id='EXAMPLE.A', issuer_id='issuer', share_class='COMMON',
        share_basis='CURRENT_TRADED_COMMON_SHARE', currency='KRW', assessment_date=date(2026,12,17),
        completed_session=date(2026,12,16), source_generation='synthetic')
    den = denominator(sub,FY1)
    row = proposal(den,FY1,basis='BUSINESS_JUDGMENT',eps_factors=FACTORS,
                   boundary_rationales=dict(low='위축',base='둔화',high='유지'))
    args = dict(subject=sub,denominators=[den],include_reported_eps=True,include_eps_factors=True)
    assert Draft202012Validator(proposal_schema(**args)).is_valid([row.model_dump(mode='json')])
    cat = compile_method_catalog(**args,proposals=[row],
        evidence=[evidence(sub,'BUSINESS_DRIVER','owned-driver'),evidence(sub,'COUNTEREVIDENCE','owned-risk')])
    c, = cat['candidates']
    assert c['calculation']['prices'] == dict(low=30.,base=67.2,high=108.)
    q = dict(denominator_ref=den.ref_id, quote_state='QUALIFIED_COMPLETED_CLOSE',quote_value=60.)
    assert multiple_stress(c,q)['fixed_multiple_change_pct']['low'] == 0.
    assert multiple_stress(c,dict(q,quote_state='CONFLICT')) is None
    with pytest.raises(ValidationError):
        Proposal.model_validate(dict(row.model_dump(), eps_factors=dict(FACTORS,high=float('nan'))))
