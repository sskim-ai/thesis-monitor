"""R4-R4 output representation; R3 evidence semantics remain unchanged."""
from app.services.accepted_directional_balance_service import (
    compatible_buy_scores, accepted_directional_balance, DIRECTION_BALANCE_OUTPUT_RULE,
)
from scripts import m12ds_r3_schemas as r3
from app.services.business_quality_guidance import BUSINESS_QUALITY_GUIDANCE

obj, enum, string, refs = r3.obj, r3.enum, r3.string, r3.refs
from scripts import m12ds_r4_r4_policy as policy
DOCUMENT_LABEL_RULE = '''Document labels must follow the selected source's explicit document_evidence_class.
AUDITOR_REVIEWED_INTERIM_STATEMENT means an auditor-reviewed interim statement, not a preliminary
earnings release and not an audited annual statement. A legacy preliminary_earnings storage type
does not override this proven document description. Do not change evidence authority or direction
because of this presentation label. If no class is proven, use a neutral filed-statement description.'''
from scripts.m12ds_r2_schemas import ECONOMIC_BUSINESS_GUIDANCE

A_BUSINESS_GUIDANCE = '''Classify the supplied business's current economic characteristics,
not its ticker or a permanent sector template. A mature cash-generating business can also
have capital-intensive growth projects; a cyclical business can have structural product
advantages. Use eligible non-price evidence about durable profitability, actual business
execution, capital intensity, financing, and per-share value where present. Missing facts
are limits on the classification, not adverse observations. Keep this classification
independent of valuation multiples, price and technical timing. Where business_assessment is
available, use archetype_context_refs to cite the original context behind the classification.
Treat filing_context_only as reported business context. Keep original issuer, document, currency,
units and periods. A cumulative cash-flow observation is not a quarterly flow or comparable to
a quarterly income amount as a direct ratio. Do not combine different reporting scopes or
transfer issuer figures to a traded share unit. These refs do not grant recurring-profit,
valuation denominator, tier support or trade authority.
Keep archetype_supporting_claim_refs and valuation tier permissions separate.''' + '\n' + BUSINESS_QUALITY_GUIDANCE

ASSESSMENT_RULE = """Where business_assessment is requested, write short Korean qualitative reasons,
using exact refs from this subject. Return only evidenced facets, with at most one assessment
per facet. Synthesize different supported subtopics within that facet's single reason and
its existing reference limit; preserve their scope distinctions and important counterevidence.
Explain what actually drove the
change, recurring versus cyclical economics and cash/per-share consequences where supported.
Distinguish reporting entity, segment, period and attributed plans from realized outcomes.
Keep reason text free of digits. Leave amounts to the registered numeric renderer. For EVERY selected adverse observation assess
CURRENT_MATERIAL (claim ACTIVE_MATERIAL_RISK), ORDINARY_BURDEN or UNRESOLVED (claim CONTEXT_ONLY).
Cite its parent source ref and important supporting or countervailing context. Assess size, duration
and remaining cash or financing burden. A single-period decline alone does not establish materiality
or persistence. A management assertion or forecast alone cannot establish recovery."""
CORE_PROMPT = ASSESSMENT_RULE + "\n" + r3.CORE_PROMPT + "\n" + DOCUMENT_LABEL_RULE + "\n" + ECONOMIC_BUSINESS_GUIDANCE + "\n" + BUSINESS_QUALITY_GUIDANCE
B_PROMPT = """Use the accepted business_assessment in the Overall and Holder reasoning. Interpret
related revenue, profit and margin changes together. Carry ordinary burdens into the economic
counterargument. Cite the original context used for each axis in business_reason_refs when available.
Preserve frozen active risk, and distinguish it from missing evidence.""" + "\n" + r3.B_PROMPT + "\n" + DIRECTION_BALANCE_OUTPUT_RULE + "\n" + DOCUMENT_LABEL_RULE + "\n" + ECONOMIC_BUSINESS_GUIDANCE + "\n" + BUSINESS_QUALITY_GUIDANCE


def core_schema(inputs):
    schema = r3.core_schema(inputs)
    for ticker, context in inputs.items():
        if context.get('business_assessment_version') != 1:
            continue
        observations = context['observed_propositions']
        allowed = policy.business_refs(context['economic_context'], observations)
        adverse = [oid for oid, row in observations.items() if row['effect'] in policy.ADVERSE]
        citation = refs(allowed, 1, 4)
        facet = obj({'facet': enum(policy.BUSINESS_FACETS), 'reason': string(maximum=230),
                     'evidence_refs': citation})
        risks = refs([])
        if adverse:
            risk = obj({'observation_id': enum(adverse), 'assessment': enum(policy.RISK_ASSESSMENTS),
                        'reason': string(maximum=230), 'evidence_refs': citation})
            risks = {'type': 'array', 'maxItems': min(8, len(adverse)), 'items': risk}
        row = schema['properties']['cores']['properties'][ticker]
        row['properties']['business_assessment'] = obj({
            'facets': {'type': 'array', 'maxItems': len(policy.BUSINESS_FACETS), 'items': facet},
            'risk_materiality': risks})
        row['required'].append('business_assessment')
    return schema


def decision_schema(cap, valuation, entry_catalog):
    schema = r3.decision_schema(cap, valuation, entry_catalog)
    for branch in schema['properties']['overall']['anyOf']:
        props = branch['properties']
        direction = props['overall_direction']['enum'][0]
        props['directional_buy_score'] = {'type':'number','enum':list(compatible_buy_scores(direction))}
    return schema


def with_business_reason_refs(schema, assessment):
    available = {ref for group in assessment.values() for row in group for ref in row['evidence_refs']}
    if available:
        schema['properties']['business_reason_refs'] = obj({'overall': refs(available, 0, 4),
                                                            'holder': refs(available, 0, 4)})
        schema['required'].append('business_reason_refs')
    return schema


def normalize_decision(raw):
    row = r3.normalize_decision(raw)
    if 'business_reason_refs' in raw:
        row['business_reason_refs'] = {axis: list(raw['business_reason_refs'][axis]) for axis in ('overall', 'holder')}
    accepted_directional_balance(row['directional_buy_score'],row['overall_direction'])
    return row
