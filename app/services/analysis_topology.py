"""Names and ordering of the two supported analysis paths.

Legacy documents omit the topology field. A new path is selected only by a
frozen configuration/ModelPlan; an old acceptance is never a new stage call.
"""
LEGACY = 'CANONICAL_PRODUCTION'
INTEGRATED = 'INTEGRATED_ANALYSIS_V1'
TOPOLOGIES = (LEGACY, INTEGRATED)
INTEGRATED_CONTRACT = 'unified-integrated-analysis-v1'
BUSINESS = 'BUSINESS_CORE'
DECISION = 'INVESTMENT_DECISION'


def model_stages(topology=LEGACY):
    if topology == LEGACY:
        return ('MARKET', 'CORE', 'A', 'B', 'B2')
    if topology == INTEGRATED:
        return ('MARKET', BUSINESS, DECISION)
    raise ValueError('unknown_analysis_topology')


def research_stages(topology=LEGACY):
    return (*model_stages(topology), 'VALIDATE', 'RENDER')


def binding_topology(binding):
    stages = set((binding or {}).get('slot_stages', {}).values())
    if stages & {BUSINESS, DECISION}:
        if stages - {'MARKET', BUSINESS, DECISION}:
            raise ValueError('mixed_analysis_topologies')
        return INTEGRATED
    return LEGACY


def business_stage(binding):
    return BUSINESS if binding_topology(binding) == INTEGRATED else 'CORE'


def decision_stage(binding):
    return DECISION if binding_topology(binding) == INTEGRATED else 'B2'


def is_business(stage):
    return stage in ('CORE', BUSINESS)


def is_decision(stage):
    return stage in ('B2', DECISION)


def request_topology(request):
    return request.get('snapshot', {}).get('child_binding', {}).get('analysis_topology', LEGACY)
