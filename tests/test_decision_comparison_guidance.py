"""New guidance stays outside old requests and does not rewrite observations."""

from copy import deepcopy
from hashlib import sha256

import pytest

from app.services.decision_comparison_guidance import (
    B2_GUIDANCE, B_GUIDANCE, FINANCIAL_BRIDGE_GUIDANCE, MARKER, VERSION,
    b2_guidance_for, b_guidance_for, financial_guidance_for,
)
from app.services.new_buyer_v2_contract import prompt_for


def _legacy_b2():
    return dict(
        prompt_version=('newbuyer-b2-v2-qualified-multiple-context-v2'
                        '-business-method-link-v1-business-quality-v2'
                        '-economic-reason-v2-complete-method-reason-v1'),
        schema_version=('newbuyer-b2-v2-closed-output-v1'
                        '-economic-reason-v2-complete-method-reason-v1'),
        step2_quality_version=1, economic_context={'observations': []},
        valuation_method_owner={'inputs': {'economic_review_context': {
            'version': 'ECONOMIC_REVIEW_CONTEXT_V1',
            'scenario_guidance_version': 'CONDITIONAL_SCENARIO_ASSUMPTIONS_V1',
        }}},
    )


def test_legacy_prompt_bytes_and_input_are_preserved():
    context = _legacy_b2()
    before = deepcopy(context)
    # Recorded from the accepted public base before adding this guidance.
    assert sha256(prompt_for(context).encode()).hexdigest() == (
        'f06570e09654335a12db7d2985f34d68c71171f9a7c4279a6accf6eccf9c467b')
    assert b2_guidance_for(context) == ''
    assert context == before


@pytest.mark.parametrize('marker', [None, '', 'decision-comparison-v0', True])
def test_absent_or_unrecognized_version_does_not_change_old_stage_prompts(marker):
    context = {MARKER: marker, 'observations': [{'kind': 'REPORTED_FACT'}]}
    assert b2_guidance_for(context) == ''
    assert financial_guidance_for(context) == ''
    assert b_guidance_for(context) == ''


@pytest.mark.parametrize('market', ['KR', 'US'])
def test_new_market_context_gets_guidance_without_changing_evidence_or_actions(market):
    context = {MARKER: VERSION, 'market': market,
               'observations': [{'scope': 'consolidated', 'period': '2026-Q3',
                                 'source_ref': 'preserved-filing', 'tax': None}],
               'frozen_holder': 'HOLDABLE', 'NO_SEND': True}
    before = deepcopy(context)
    assert b2_guidance_for(context) == B2_GUIDANCE
    assert financial_guidance_for(context) == FINANCIAL_BRIDGE_GUIDANCE
    assert b_guidance_for(context) == B_GUIDANCE
    assert context == before


def test_batch_context_is_supported_without_promoting_private_embedded_marker():
    supplied = {MARKER: VERSION, 'observations': [{'source_ref': 'owned'}]}
    batch = {'KR_TEST': supplied, 'US_TEST': {'observations': []}}
    before = deepcopy(batch)
    assert financial_guidance_for(batch) == FINANCIAL_BRIDGE_GUIDANCE
    assert b_guidance_for(batch) == B_GUIDANCE
    assert b2_guidance_for(batch) == ''  # B2 needs its own request marker.
    assert batch == before
    private = {'KR_TEST': {'independent_analysis': supplied}}
    assert financial_guidance_for(private) == ''
    assert b_guidance_for(private) == ''


def test_unstructured_evidence_cannot_supply_a_request_marker():
    for context in (None, [ {MARKER: VERSION} ], MARKER + '=' + VERSION):
        assert b2_guidance_for(context) == ''
        assert financial_guidance_for(context) == ''
        assert b_guidance_for(context) == ''
