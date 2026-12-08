"""Read-only B2 compatibility for the frozen pre-change Dec 8 source bytes.

All component hashes were computed from audit/reconstructed_preimage/regular,
not from whichever modules happen to be installed at read time. This composition
only replaces validator_sha256 inside archived verification; the original
request, schema, policy, authority and accepted output still require verification.
"""
import re

from app.services.unified_snapshot_contract import digest

REVIEWED_RELEASE = '390bad95'
REVIEWED_MODULE_SHA256 = {
    'new_buyer_request_owner': 'df11b6ed82d2b6d1e10bf81ebf8d32f1d632ed0a18ac8e6b719424ec08f3efd1',
    'new_buyer_v2_contract': '0f3e2dccb375da5fc22155a37f4d734fc8d1502c0e2cec99f69569795a40833c',
    'new_buyer_base_contract': '14f6dfdedafa50579ef69b46dc6eb40782db2a9beea4737042e35429e6800215',
    'new_buyer_compact_output': '78a1082d518f334dc69da78b725cc9bb8a7a92fdb99ddd11520304e97b9544ef',
    'model_input_projection': '36e3108fbaca77276df3ec3e54d54c6210296bb8aca6e135214f4f4db71069f6',
    'valuation_method_owner': '055987c42a3242d3a9fe375612db5fc77f5d30f3103f6f14080213e8932f78cf',
    'valuation_method_scenarios': '8db8834f55682bc3954d0225c47199de7bf0733dd3a7cefa2173fe195159bcfe',
    'valuation_history_windows': 'cd07e0e7cd0f4cf11ea82435eddf78cc5d58d04ffbf6988a77886ef26e65d720',
    'economic_review_context': '56b1afc8719bc44592aa8fa3d1f2ea90c6b28cdb79314ac5cb18a2d69c773356',
    'economic_entry_review': 'a4aaae5c680b5cb0c3c459c75a1bed3f00df2860e07d40b343865e94ba96b509',
    'dart_batch2_context': '4fb099a946e46d18487264c7772d103115c032f93723becabe5e0405756f1be1',
    'source_quality_presentation': '8ceac859637157eb49d3457daba9c6b7c1699ed855317824320e439e5508430d',
    'exact_research_holder_review': 'f72404ea4d55d9c60b9591733f6f62a74d65ab5a701fb423ccd6c048e5a84d05',
    'exact_research_holder_quantitative': 'eac9e3faaead4ae650e0b2480f88bced66684c03749661aa34909adcef40b577',
    'research_holder_math': 'd3e9fbd3a93c1c983a09df95139bc25b6977c8d632fbffbee6e78a3ab4727fce',
    'entry_execution_context': 'aea43039ccbd2fe8858bea4c9a6b8ee663ebf25749f048aebd366500910d7e8d',
}
_BASE_CONTRACT = 'newbuyer-qualified-valuation-context-v2'
_COMPACT_CONTRACTS = frozenset({
    'newbuyer-qualified-valuation-context-v3-compact-wire',
    'newbuyer-qualified-valuation-context-v4-single-evidence-wire',
})
_PROMPT_SUFFIXES = (
    '-official-current', '-step2', '-native-technical', '-comparison-v1',
    '-entry-execution-v1', '-entry-structure', '-business-method-link-v1',
    '-business-quality-v2', '-dart-contract-clauses-v2', '-economic-context',
    '-native-valuation-reference', '-historical-price-context', '-price-methods',
    '-economic-method-v1', '-personal-holder-v1', '-source-quality-v1',
    '-source-quality-v2', '-source-quality-v3',
)
_SCHEMA_SUFFIXES = (
    '-official-current', '-step2', '-native-technical', '-optional-change-v1',
    '-entry-execution-v1', '-entry-structure-refs', '-economic-reason',
    '-native-reference-refs', '-historical-price-review', '-price-methods',
    '-economic-method-v1', '-personal-holder-v1',
)


def _known_version(value, prefix, suffixes):
    if not isinstance(value, str) or not value.startswith(prefix):
        return False
    tail = value[len(prefix):]
    pattern = '|'.join(re.escape(item) for item in suffixes)
    return (re.fullmatch('(?:' + pattern + ')*', tail) is not None
            and len(re.findall(pattern, tail)) == len(set(re.findall(pattern, tail))))


def _reviewed_shape(request, current):
    if (request.get('contract') not in {_BASE_CONTRACT, *_COMPACT_CONTRACTS}
            or current.get('contract_version') != _BASE_CONTRACT
            or not _known_version(current.get('prompt_version'),
                'newbuyer-b2-v2-qualified-multiple-context-v2', _PROMPT_SUFFIXES)
            or not _known_version(current.get('schema_version'),
                'newbuyer-b2-v2-closed-output-v1', _SCHEMA_SUFFIXES)):
        return False
    if ('fy1_filing_chronology_version' in current
            and current['fy1_filing_chronology_version'] != 'FY1_FILING_CHRONOLOGY_V1'):
        return False
    quality = current.get('source_quality_context')
    if 'source_quality_context' in current and (not isinstance(quality, dict)
            or quality.get('contract') not in {
                'source-quality-presentation-v1', 'source-quality-presentation-v2',
                'source-quality-presentation-v3'}):
        return False
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context')
    if review is not None and (not isinstance(review, dict)
            or review.get('version') != 'ECONOMIC_REVIEW_CONTEXT_V1'
            or ('post_selection_presentation_version' in review
                and review['post_selection_presentation_version'] not in {
                    'ECONOMIC_ENTRY_PRESENTATION_V1', 'ECONOMIC_ENTRY_PRESENTATION_V2'})):
        return False
    for row in current.get('economic_context', {}).get('observations', ()):
        version = row.get('observation', {}).get('selection_version')
        if version is not None and version not in {
                'FILING_EVIDENCE_COVERAGE_V2', 'DART_ECONOMIC_CONTEXT_V1',
                'DART_COMPARATIVE_BUSINESS_V1', 'DART_COMPARATIVE_COVERAGE_V1'}:
            return False
    holder = current.get('personal_holder_context')
    if 'personal_holder_context' in current and (not isinstance(holder, dict)
            or holder.get('contract') != 'tm-exact-holder-adjudication-v1'):
        return False
    if holder is not None and 'quantitative_context' in holder:
        quantitative = holder['quantitative_context']
        if (not isinstance(quantitative, dict)
                or quantitative.get('contract') != 'tm-private-holder-quantitative-v1'):
            return False
    entry = current.get('entry_execution_context')
    if 'entry_execution_context' in current and (not isinstance(entry, dict)
            or entry.get('contract') != 'selected-entry-execution-context-v1'):
        return False
    return True


def reviewed_components(request, current):
    """Reproduce only the component selection implemented by the frozen release."""
    if not _reviewed_shape(request, current):
        raise ValueError('dec08_archive_shape_not_reviewed')
    names = ['new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract']
    if request['contract'] in _COMPACT_CONTRACTS:
        names.extend(('new_buyer_compact_output', 'model_input_projection'))
    if 'valuation_method_owner' in current or 'valuation_method_catalog' in current:
        names.extend(('valuation_method_owner', 'valuation_method_scenarios', 'valuation_history_windows'))
        review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') or {}
        if review.get('version') == 'ECONOMIC_REVIEW_CONTEXT_V1':
            names.append('economic_review_context')
        if 'post_selection_presentation_version' in review:
            names.append('economic_entry_review')
    if 'fy1_filing_chronology_version' in current:
        names.append('dart_batch2_context')
    if (current.get('source_quality_context') or {}).get('contract') == 'source-quality-presentation-v3':
        names.append('source_quality_presentation')
    if 'personal_holder_context' in current:
        names.append('exact_research_holder_review')
        if 'quantitative_context' in current['personal_holder_context']:
            names.extend(('exact_research_holder_quantitative', 'research_holder_math'))
    if 'entry_execution_context' in current:
        names.append('entry_execution_context')
    return [REVIEWED_MODULE_SHA256[name] for name in names]


def reviewed_archive_pins(request, current):
    if not _reviewed_shape(request, current):
        return set()
    return {digest(reviewed_components(request, current))}
