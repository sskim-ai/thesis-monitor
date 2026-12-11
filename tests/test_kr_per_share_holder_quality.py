"""Q03/Q04: retained reported EPS placement and generation-only holder wording.

Source values are exact excerpts of the 2026-12-11 Korean regular run. Tests
exercise existing selector/context/schema owners; they never accept an original
response, reseal a Source, collect data or invoke a model.
"""
from copy import deepcopy
import json
from pathlib import Path
import socket
import sqlite3

import pytest

from app.services import canonical_monitoring_input as pre
from app.services import integrated_business_core as combined
from app.services import integrated_decision_guidance as guidance
from app.services import canonical_monitoring_domain as domain
from app.services.unified_snapshot_contract import digest
from scripts.m12cq_two_pass_contract import pass_a_leakage_scan


FIXTURE = Path(__file__).with_name('fixtures') / 'kr_quality_per_share.json'
SUBJECTS = tuple(json.loads(FIXTURE.read_text())['subjects'])


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('Q03/Q04 boundaries forbid network and operating databases')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(sqlite3, 'connect', denied)


def retained(ticker):
    item = json.loads(FIXTURE.read_text())['subjects'][ticker]
    assert digest(item['source_owner_output']) == item['source_owner_output_sha256']
    view = deepcopy(item['view_excerpt'])
    view['valuation_view']['official_per_share']['PER'] = deepcopy(item['source_owner_output'])
    return item, view


def assessment(refs):
    # New test-only prose, not a repair or reacceptance of any original output.
    return dict(facets=[dict(facet='PER_SHARE',
        reason='보고된 주당이익의 기간별 변화를 사업 수익의 지속성과 함께 검토한다.',
        evidence_refs=list(refs))], risk_materiality=[])


@pytest.mark.parametrize('ticker', SUBJECTS)
def test_retained_owner_selection_reaches_core_without_new_values_or_authority(ticker):
    item, view = retained(ticker)
    before = deepcopy(view)
    original = dict(observations=[], relationships=[], classification={})
    economic = pre.with_reported_per_share_context(original, view)
    rows = economic['observations']
    expected = item['expected_existing_filing_observations']
    assert [row['observation'] for row in rows] == expected
    assert len(rows) == 4
    assert [row['ref_id'] for row in rows] == [row['occurrence_id'] for row in expected]
    assert {row['kind'] for row in rows} == {'REPORTED_EPS_CONTEXT_ONLY'}
    assert {row['observation']['period_type'] for row in rows} == {'QUARTER', 'INTERIM_CUMULATIVE'}
    for row in rows:
        assert row['as_of'] == row['observation']['period_end']
        assert row['observation']['statement_basis'] == 'CFS'
        assert row['observation']['subject_class'] == 'ORDINARY'
        assert row['observation']['profit_scope'] == 'TOTAL'
    combined.require_business_input_isolation(economic)
    assert not economic['relationships']  # no new comparison calculation
    assert original == dict(observations=[], relationships=[], classification={})
    assert view == before
    assert pre.with_reported_per_share_context(economic, view) == economic


@pytest.mark.parametrize('ticker', SUBJECTS)
def test_same_original_refs_survive_pass_a_and_b_context_projection(ticker):
    item, view = retained(ticker)
    a_source = item['a_context_excerpt']
    before = deepcopy((view, a_source))
    refs = [r['occurrence_id'] for r in item['expected_existing_filing_observations']]
    assert pre.pass_a_filing_context(view, a_source) == []  # old default unchanged
    exclusions = {}
    rows = pre.pass_a_filing_context(view, a_source,
        include_reported_per_share=True, exclusions=exclusions)
    assert [row['ref_id'] for row in rows] == refs and not exclusions
    assert pass_a_leakage_scan(rows)['status'] == 'PASS'
    a_context = dict(a_source, filing_context_only=rows)
    selected = assessment(refs)
    assert pre.pass_a_business_assessment(a_context, selected) == selected

    # B's real economic projection and visibility owner retain exactly the same
    # facet refs. The fixture omits unrelated financial/chart bodies deliberately.
    b_source = dict(decision_evidence=[], source_use_projection={'source_permissions': []})
    classification = dict(archetype='UNRESOLVED', valuation_regime_tier='UNRESOLVED',
                          archetype_context_refs=refs)
    old = pre.economic_context(view, b_source, classification)
    new = pre.economic_context(view, b_source, classification, include_reported_per_share=True)
    assert old['observations'] == [] and 'archetype_context_refs' not in old['classification']
    assert [row['ref_id'] for row in new['observations']] == refs
    assert new['classification']['archetype_context_refs'] == refs
    visible = domain.c.policy.visible_business_assessment(selected, set(refs))
    assert visible == selected
    schema = domain.c.schemas.with_business_reason_refs({'properties': {}, 'required': []}, visible)
    for axis in ('overall', 'holder'):
        assert set(schema['properties']['business_reason_refs']['properties'][axis]['items']['enum']) == set(refs)
    assert (view, a_source) == before
    assert not (set(refs) & {row['ref_id'] for row in a_source['source_use_projection']['source_permissions']})


@pytest.mark.parametrize('case', ['empty', 'unmatched_share_class', 'unqualified_scope', 'bridge', 'us'])
def test_absent_or_unqualified_context_does_not_fill_optional_facet(case):
    _, view = retained('005930')
    proof = view['valuation_view']['official_per_share']['PER']
    if case == 'empty':
        proof['observations'] = []
        proof['annual_references'] = []
    elif case == 'unmatched_share_class':
        proof['traded_share_class_unmatched'] = True
    elif case == 'unqualified_scope':
        for row in proof['observations'] + proof['annual_references']:
            row['subject_class'] = 'UNRESOLVED'
    elif case == 'bridge':
        view['selected_financial_owner']['bridge_receipt'] = {'fixture': True}
    else:
        view['market'] = 'us'
        view['selected_financial_owner']['owner_type'] = 'direct_sec'
    economic = dict(observations=[], relationships=[])
    assert pre.reported_per_share_observations(view) == []
    assert pre.with_reported_per_share_context(economic, view) == economic


def test_existing_pass_a_explicit_exclusion_still_owns_visibility():
    item, view = retained('005930')
    refs = [r['occurrence_id'] for r in item['expected_existing_filing_observations']]
    exclusions = {}
    rows = pre.pass_a_filing_context(view, item['a_context_excerpt'],
        include_reported_per_share=True, prohibited_refs=[refs[0]], exclusions=exclusions)
    assert {row['ref_id'] for row in rows} == set(refs[1:])
    assert exclusions == {refs[0]: 'A_EXPLICIT_SOURCE_EXCLUSION'}
    assert pre.pass_a_business_assessment(dict(item['a_context_excerpt'], filing_context_only=rows),
        assessment(refs)) == dict(facets=[], risk_materiality=[])


def test_new_core_builder_adds_only_context_and_optional_facet_refs(monkeypatch):
    from tests.test_integrated_business_core import session_fixture
    session, original, _ = session_fixture(monkeypatch, ticker='005930')
    item, view = retained('005930')
    session.prepared['005930']['view'] = view
    before = deepcopy(session.prepared)
    contexts, schema, _ = combined.build_request_parts(session,
        dict(market='kr', batch=1, subjects=['005930']))
    current = contexts['005930']
    refs = {row['occurrence_id'] for row in item['expected_existing_filing_observations']}
    assert current['authority'] == session.chains['005930']['authority']
    assert current['metadata'] == original['metadata']
    assert current['observed_propositions'] == original['observed_propositions']
    assert current['frozen_fact_fields'] == original['frozen_fact_fields']
    assert not (refs & {r['source_ref'] for r in current['observed_propositions'].values()})
    facets = schema['properties']['cores']['properties']['005930']['properties']['business_assessment']['properties']['facets']
    assert refs <= set(facets['items']['properties']['evidence_refs']['items']['enum'])
    assert facets.get('minItems', 0) == 0
    combined.require_business_input_isolation(contexts)
    assert session.prepared == before


def without_descriptions(value):
    if isinstance(value, dict):
        return {k: without_descriptions(v) for k, v in value.items() if k != 'description'}
    if isinstance(value, list):
        return [without_descriptions(v) for v in value]
    return value


def test_holder_guidance_explains_current_preference_without_new_constraints():
    schema = {'properties': {'decision': {'properties': {'holder_axis': {
        'type': 'object', 'properties': {
            'holder': {'enum': ['HOLDABLE', 'REVIEW', 'REDUCE']},
            'holder_reason': {'type': 'string', 'maxLength': 500},
            'holder_valuation_refs': {'type': 'array', 'items': {'enum': ['owned:PBR']}}},
        'required': ['holder', 'holder_reason', 'holder_valuation_refs']}}},
        'new_buyer_shadow': {'anyOf': []}}}
    before = deepcopy(schema)
    annotated = guidance.with_reason_descriptions(schema)
    holder = annotated['properties']['decision']['properties']['holder_axis']['properties']
    assert guidance.HOLDER_REASON in holder['holder_reason']['description']
    assert guidance.AXIS_VALUATION_REFS in holder['holder_reason']['description']
    assert guidance.HOLDER_REASON in guidance.prompt_guidance()
    assert 'preferred now' in guidance.HOLDER_REASON
    assert 'holder axis\'s own allowed valuation refs' in guidance.HOLDER_REASON
    assert 'if you think the expected reward is small' in guidance.HOLDER_REASON
    assert 'price/technical evidence alone cannot create' in guidance.HOLDER_REASON
    assert 'invent holdings, taxes or costs' in guidance.HOLDER_REASON
    assert without_descriptions(annotated) == before
    assert schema == before
