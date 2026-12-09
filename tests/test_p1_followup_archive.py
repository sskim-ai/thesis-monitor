"""New presentation markers cannot reuse retained Batch 3 authority."""
from copy import deepcopy

import pytest

from app.services import new_buyer_request_owner as b2
from app.services.b2_batch3_archive_pins import (
    has_followup_marker, reviewed_archive_pins, reviewed_components,
)
from app.services.production_b2_execution import _archive_validator_pins, verify_authorization
from tests.test_production_economic_methods import request_and_auth


@pytest.mark.parametrize('marker', ['fy1', 'fy1_null', 'quality_v3', 'presentation_v2', 'coverage'])
def test_each_new_marker_independently_closes_old_compositions(tmp_path, marker):
    request, _, _ = request_and_auth(tmp_path, reviewed=True, legacy_batch3a=True)
    current = deepcopy(b2.semantic_input(request))
    if marker in ('fy1', 'fy1_null'):
        current['fy1_filing_chronology_version'] = (
            'FY1_FILING_CHRONOLOGY_V1' if marker == 'fy1' else None)
    elif marker == 'quality_v3':
        current['source_quality_context'] = {'contract': 'source-quality-presentation-v3'}
    elif marker == 'presentation_v2':
        current['valuation_method_owner']['inputs']['economic_review_context'][
            'post_selection_presentation_version'] = 'ECONOMIC_ENTRY_PRESENTATION_V2'
    else:
        current['economic_context'] = {'observations': [
            {'observation': {'selection_version': 'DART_COMPARATIVE_COVERAGE_V1'}}]}
    assert has_followup_marker(current)
    assert reviewed_archive_pins(request, current) == set()
    with pytest.raises(ValueError, match='batch3_archive_shape_not_reviewed'):
        reviewed_components(request, current, release='BATCH3A')
    with pytest.raises(ValueError, match='batch3_archive_shape_not_reviewed'):
        reviewed_components(request, current, release='BATCH3B')


@pytest.mark.parametrize('archived', [False, True])
def test_actual_new_request_rejects_both_retained_pins(tmp_path, monkeypatch, archived):
    build = b2.build_request
    monkeypatch.setattr(b2, 'build_request', lambda **kw: build(**kw, step2_quality=True))
    request, auth, binding = request_and_auth(tmp_path, reviewed=True)
    semantic = b2.semantic_input(request)
    assert semantic['fy1_filing_chronology_version'] == 'FY1_FILING_CHRONOLOGY_V1'
    assert semantic['source_quality_context']['contract'] == 'source-quality-presentation-v4'
    assert semantic['valuation_method_owner']['inputs']['economic_review_context'][
        'post_selection_presentation_version'] == 'ECONOMIC_ENTRY_PRESENTATION_V2'
    # A later reviewed release may supply its own archive pin; the two old
    # Batch 3 compositions below must still be refused.
    # Produced by the actual retained 3A and 3B modules in independent processes
    # over this same compact economic-method validator component composition.
    for pin in ('e4ba14fe2d1b478475dba6e6635b6776951bba968920ee48ec52a0245bbfc4d3',
                '76b345e59284259e916e3ab710ee9736b8e419901ef59eec68a2ac3cf1d9d11f'):
        old = auth.model_copy(update={'validator_sha256': pin})
        with pytest.raises(ValueError, match='production_b2_detached_authorization_drift'):
            verify_authorization(request, old, **binding, archived=archived)
    verify_authorization(request, auth, **binding, archived=archived)


@pytest.mark.parametrize('marker', ['scenario', 'prose_prompt', 'prose_schema', 'quality', 'quality_prompt'])
def test_each_dec09_marker_alone_closes_all_older_archive_compositions(tmp_path, marker):
    from app.services.new_buyer_v2_contract import METHOD_REVIEW_PROSE_SUFFIX
    request, _, _ = request_and_auth(tmp_path, reviewed=True, legacy_batch3a=True)
    assert _archive_validator_pins(request)
    request = deepcopy(request)
    current = b2.semantic_input(request)
    if marker == 'scenario':
        current['valuation_method_owner']['inputs']['economic_review_context'][
            'scenario_guidance_version'] = 'CONDITIONAL_SCENARIO_ASSUMPTIONS_V1'
    elif marker.startswith('prose_'):
        current['prompt_version' if marker == 'prose_prompt' else 'schema_version'] += METHOD_REVIEW_PROSE_SUFFIX
    elif marker == 'quality':
        current['source_quality_context'] = {'contract': 'source-quality-presentation-v4'}
    else:
        current['prompt_version'] += '-source-quality-v4'
    # This directly checks archive composition selection; the deliberately
    # unsealed synthetic mutation is never dispatched or treated as a request.
    assert _archive_validator_pins(request) == set()


def test_nonstep2_research_guidance_cannot_borrow_dec08_or_dec09_pin(tmp_path):
    from app.services import b2_dec08_archive_pins, b2_dec09_archive_pins
    request, auth, binding = request_and_auth(tmp_path, reviewed=True)
    current = b2.semantic_input(request)
    assert 'source_quality_context' not in current
    assert current.get('step2_quality_version') != 1
    assert 'scenario_guidance_version' in current['valuation_method_owner']['inputs']['economic_review_context']
    # Dec 8's historical shape checker predates the additional marker. The
    # combined resolver must nevertheless deny all historical code pins.
    old_pins = b2_dec08_archive_pins.reviewed_archive_pins(request, current)
    assert old_pins
    assert not b2_dec09_archive_pins.reviewed_archive_pins(request, current)
    assert _archive_validator_pins(request) == set()
    verify_authorization(request, auth, **binding, archived=True)
    for old_pin in old_pins:
        with pytest.raises(ValueError, match='production_b2_detached_authorization_drift'):
            verify_authorization(request, auth.model_copy(update={'validator_sha256': old_pin}),
                                 **binding, archived=True)
