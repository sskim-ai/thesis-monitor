"""Read compatibility for inspected pre-quality-release validators.

These byte pins were reproduced from the delivered regular/engine sources.
They only replace validator_sha256 during archived verification: request bytes,
semantic policy, identity, authority and all other authorization fields remain
exact. No current dispatch can borrow a historical validator.
"""
from app.services.unified_snapshot_contract import digest

REVIEWED_MODULE_SHA256 = {'entry_execution_context': 'aea43039ccbd2fe8858bea4c9a6b8ee663ebf25749f048aebd366500910d7e8d',
 'exact_research_holder_quantitative': 'eac9e3faaead4ae650e0b2480f88bced66684c03749661aa34909adcef40b577',
 'exact_research_holder_review': 'f72404ea4d55d9c60b9591733f6f62a74d65ab5a701fb423ccd6c048e5a84d05',
 'model_input_projection': '36e3108fbaca77276df3ec3e54d54c6210296bb8aca6e135214f4f4db71069f6',
 'new_buyer_base_contract': '14f6dfdedafa50579ef69b46dc6eb40782db2a9beea4737042e35429e6800215',
 'new_buyer_compact_output': '78a1082d518f334dc69da78b725cc9bb8a7a92fdb99ddd11520304e97b9544ef',
 'new_buyer_request_owner': 'a5f1d843c2f0cbf587f1e81170a47f7aeed9de483490b6e2c4d8e846fede1005',
 'new_buyer_v2_contract': '67a671caf54a6814d5c1bd42c2c532c5d0d8dd0ed4d2164c8c05252ca8cf5568',
 'research_holder_math': 'd3e9fbd3a93c1c983a09df95139bc25b6977c8d632fbffbee6e78a3ab4727fce',
 'valuation_history_windows': 'cd07e0e7cd0f4cf11ea82435eddf78cc5d58d04ffbf6988a77886ef26e65d720',
 'valuation_method_owner': '0494effe323eb231ec1520234289cc315f75544e6e34ef2fdd5d7a433548a271',
 'valuation_method_scenarios': '8db8834f55682bc3954d0225c47199de7bf0733dd3a7cefa2173fe195159bcfe'}

# Verified at ee89a081 and 31c20a56, including the retained US 12/04
# authorization. The other validator module bytes are identical.
_PRE_Q01_OVERRIDES = {
    'new_buyer_request_owner': '6bd480b0f0de35281e2440d2904baa39638526565e11fcd221bc25c9e912049b',
    'new_buyer_v2_contract': '6edbb198a7b796a055f8103aaf36ee5cd9fbb3fe276a213ba8b420e8eb055556',
}

# Both ec848ebb (regular) and 64f22f59 (research) had these exact
# validator bytes before source-quality v2. All other module pins match above.
_SOURCE_QUALITY_V1_OVERRIDES = {
    'new_buyer_request_owner': 'e3bfbf9d5d06d83ff12e9d21f06a989bac791984580a1a084f356c47675149ed',
    'new_buyer_v2_contract': '2b8f74478590bd6d87f8168d87f8050804b9db91f90bebef3de97f83cc77de6f',
}


def reviewed_archive_pins(request):
    from app.services import new_buyer_request_owner as canonical
    current = canonical.semantic_input(request)
    prompt_version = current.get('prompt_version', '')
    quality = current.get('source_quality_context')
    is_source_quality = 'source_quality_context' in current or '-source-quality-v1' in prompt_version
    if current.get('valuation_method_owner', {}).get('inputs', {}).get('economic_review_context') is not None:
        return set()
    if is_source_quality and (not isinstance(quality, dict) or quality.get('contract') not in (
            'source-quality-presentation-v1', 'source-quality-presentation-v2')):
        return set()
    names = ['new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract']
    if canonical.is_compact(request):
        names.extend(('new_buyer_compact_output', 'model_input_projection'))
    if 'valuation_method_owner' in current or 'valuation_method_catalog' in current:
        names.extend(('valuation_method_owner', 'valuation_method_scenarios', 'valuation_history_windows'))
    if 'personal_holder_context' in current:
        names.append('exact_research_holder_review')
        if 'quantitative_context' in current['personal_holder_context']:
            names.extend(('exact_research_holder_quantitative', 'research_holder_math'))
    if 'entry_execution_context' in current:
        names.append('entry_execution_context')
    if is_source_quality:
        if quality.get('contract') == 'source-quality-presentation-v2':
            # Both reconstructed Batch 1 + 2A trees have exactly these pre-edit validator bytes.
            previous = {**REVIEWED_MODULE_SHA256,
                'new_buyer_request_owner': '03196e64e6bdfb4e6048f394165723ae9057a15e37e6d29cbd897ccc725f30bf',
                'new_buyer_v2_contract': 'a52c99f1b75161b6bf736ea05bea344b5348cbe45dbb859d8f8cb3be7ff353b2'}
            return {digest([previous[name] for name in names])}
        previous = {**REVIEWED_MODULE_SHA256, **_SOURCE_QUALITY_V1_OVERRIDES}
        return {digest([previous[name] for name in names])}
    before_q01 = {**REVIEWED_MODULE_SHA256, **_PRE_Q01_OVERRIDES}
    pins = {digest([before_q01[name] for name in names])}
    if '-business-quality-v2' not in prompt_version:
        pins.add(digest([REVIEWED_MODULE_SHA256[name] for name in names]))
    return pins
