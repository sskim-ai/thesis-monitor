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
    assert semantic['source_quality_context']['contract'] == 'source-quality-presentation-v3'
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
