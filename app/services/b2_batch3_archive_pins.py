"""Exact Batch 3A/3B validator compositions, for retained artifacts only.

The regular and research selected-source manifests have identical component
bytes below. The execution wrapper itself is branch-specific, and is not a
validator component. These pins never authorize fresh dispatch; all request,
schema, identity and detached authority fields must still be verified.
"""
from app.services.unified_snapshot_contract import digest

_BATCH3A = {
    'new_buyer_request_owner': '03196e64e6bdfb4e6048f394165723ae9057a15e37e6d29cbd897ccc725f30bf',
    'new_buyer_v2_contract': 'eea258ce5d918dcc729dd4c9da11d21ab5b763d026c4eca8cd22943c132c8e95',
    'new_buyer_base_contract': '14f6dfdedafa50579ef69b46dc6eb40782db2a9beea4737042e35429e6800215',
    'new_buyer_compact_output': '78a1082d518f334dc69da78b725cc9bb8a7a92fdb99ddd11520304e97b9544ef',
    'model_input_projection': '36e3108fbaca77276df3ec3e54d54c6210296bb8aca6e135214f4f4db71069f6',
    'valuation_method_owner': '2b0ca7964538276665cab0c72dd8a07b35686bd1a10849c4a2ac286d72a181b1',
    'valuation_method_scenarios': '8db8834f55682bc3954d0225c47199de7bf0733dd3a7cefa2173fe195159bcfe',
    'valuation_history_windows': 'cd07e0e7cd0f4cf11ea82435eddf78cc5d58d04ffbf6988a77886ef26e65d720',
    'economic_review_context': '56b1afc8719bc44592aa8fa3d1f2ea90c6b28cdb79314ac5cb18a2d69c773356',
    'exact_research_holder_review': 'f72404ea4d55d9c60b9591733f6f62a74d65ab5a701fb423ccd6c048e5a84d05',
    'exact_research_holder_quantitative': 'eac9e3faaead4ae650e0b2480f88bced66684c03749661aa34909adcef40b577',
    'research_holder_math': 'd3e9fbd3a93c1c983a09df95139bc25b6977c8d632fbffbee6e78a3ab4727fce',
    'entry_execution_context': 'aea43039ccbd2fe8858bea4c9a6b8ee663ebf25749f048aebd366500910d7e8d',
}
_BATCH3B = dict(_BATCH3A,
    valuation_method_owner='055987c42a3242d3a9fe375612db5fc77f5d30f3103f6f14080213e8932f78cf',
    economic_entry_review='aaac8a8dd012ac74b0a9eee0072881624bfe9b2ff95ece987a4a5d6edc37eda1')


def has_followup_marker(current):
    """No new presentation request may borrow a reviewed old validator."""
    if 'fy1_filing_chronology_version' in current:
        return True
    quality = current.get('source_quality_context')
    if quality is not None and (not isinstance(quality, dict) or quality.get('contract') not in (
            'source-quality-presentation-v1', 'source-quality-presentation-v2')):
        return True
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
    if review is not None and (not isinstance(review, dict)
            or review.get('version') != 'ECONOMIC_REVIEW_CONTEXT_V1'
            or ('post_selection_presentation_version' in review and
                review['post_selection_presentation_version'] != 'ECONOMIC_ENTRY_PRESENTATION_V1')):
        return True
    return any(row.get('observation', {}).get('selection_version') == 'DART_COMPARATIVE_COVERAGE_V1'
               for row in current.get('economic_context', {}).get('observations', ()))


def reviewed_components(request, current, *, release):
    from app.services import new_buyer_request_owner as canonical
    if release not in ('BATCH3A', 'BATCH3B') or has_followup_marker(current):
        raise ValueError('batch3_archive_shape_not_reviewed')
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
    has_presentation = review is not None and 'post_selection_presentation_version' in review
    if has_presentation and release != 'BATCH3B':
        raise ValueError('batch3_archive_shape_not_reviewed')
    pins = _BATCH3A if release == 'BATCH3A' else _BATCH3B
    names = ['new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract']
    if canonical.is_compact(request):
        names.extend(('new_buyer_compact_output', 'model_input_projection'))
    if 'valuation_method_owner' in current or 'valuation_method_catalog' in current:
        names.extend(('valuation_method_owner', 'valuation_method_scenarios', 'valuation_history_windows'))
        if review is not None:
            names.append('economic_review_context')
        if has_presentation:
            names.append('economic_entry_review')
    if 'personal_holder_context' in current:
        names.append('exact_research_holder_review')
        if 'quantitative_context' in current['personal_holder_context']:
            names.extend(('exact_research_holder_quantitative', 'research_holder_math'))
    if 'entry_execution_context' in current:
        names.append('entry_execution_context')
    return [pins[name] for name in names]


def reviewed_archive_pins(request, current):
    if has_followup_marker(current):
        return set()
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
    releases = ('BATCH3B',) if review is not None and 'post_selection_presentation_version' in review else (
        ('BATCH3A',) if review is not None else ('BATCH3A', 'BATCH3B'))
    return {digest(reviewed_components(request, current, release=release)) for release in releases}
