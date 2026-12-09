"""Read-only compatibility with the verified Dec 9 operating B2 component bytes.

The public regular c74fb8f3 and engine 9c5b73bc component bytes reproduced the
private 5bd00045 authorizations from the KR 2026-12-09 run before this change.
Only archived verification uses these pins. Original input, wire, authority,
policy and accepted output still require their existing checks.
"""
from copy import deepcopy

from app.services import b2_dec08_archive_pins as dec08
from app.services.unified_snapshot_contract import digest

REVIEWED_RELEASE = 'c74fb8f3a773d50ddff41767a5d3841197fae448'
_COMPACT_CONTRACTS = dec08._COMPACT_CONTRACTS
REVIEWED_MODULE_SHA256 = {'new_buyer_request_owner': 'b76596142d60392618ab938e1f38ef0b50310a855ad9da7e1122b9c1fcc4f931',
    'new_buyer_v2_contract': '6b134a0fa9a13fec970d09b9551482d1d88677729412e58c5769693bb84c1b3e',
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
    'entry_execution_context': 'aea43039ccbd2fe8858bea4c9a6b8ee663ebf25749f048aebd366500910d7e8d'}


def _reviewed_shape(request, current):
    # Dec 8's exact shape plus its reviewed complete-economic-reason release.
    # A new guidance, prose or source-quality generation cannot borrow this pin.
    review = current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') or {}
    if 'scenario_guidance_version' in review:
        return False
    normalized = deepcopy(current)
    suffix = '-economic-reason-v2'
    counts = [str(current.get(key, '')).count(suffix) for key in ('prompt_version', 'schema_version')]
    if counts not in ([0, 0], [1, 1]):
        return False
    if counts == [1, 1]:
        if current.get('step2_quality_version') != 1:
            return False
        for key in ('prompt_version', 'schema_version'):
            normalized[key] = normalized[key].replace(suffix, '')
    return dec08._reviewed_shape(request, normalized)


def reviewed_components(request, current):
    """Reproduce only the component selection implemented by the frozen release."""
    if not _reviewed_shape(request, current):
        raise ValueError('dec09_archive_shape_not_reviewed')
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
