"""One materiality decision per observed risk; independently grounded explanations.

The CORE claim/observation is the sole owner of directional risk. Rows in
business_assessment are explanatory context, not additional directional claims.
"""
from copy import deepcopy

from app.services.qualitative_language_validation import has_unbound_business_digits

BUSINESS_FACETS = ('PROFIT_ENGINE', 'GROWTH_AND_CYCLE', 'EARNINGS_QUALITY', 'CASH_AND_CAPITAL', 'PER_SHARE')
RISK_ASSESSMENTS = ('CURRENT_MATERIAL', 'ORDINARY_BURDEN', 'UNRESOLVED')
BUSINESS_ASSESSMENT_ERROR_CODES = frozenset({
    'business_assessment_required', 'business_assessment_without_bound_context',
    'core_business_facet_duplicate_or_unknown', 'core_business_risk_coverage',
    'core_business_risk_claim_materiality_conflict', 'core_business_risk_assessment_conflict',
    'core_business_context_ref', 'core_business_reason_needs_qualitative_text',
    'core_business_risk_parent_or_materiality', 'management_only_risk_mitigation',
})


def selected_adverse_materiality(claims, adverse_effects):
    """No last-write-wins when overlapping directional claims disagree."""
    adverse = {}
    for claim in claims:
        if claim['effect'] not in adverse_effects:
            continue
        for oid in claim['observation_ids']:
            materiality = claim['materiality']
            if oid in adverse and adverse[oid] != materiality:
                raise ValueError('core_business_risk_claim_materiality_conflict')
            adverse[oid] = materiality
    return adverse


def validate_business_assessment(assessment, *, observed, allowed, classes, adverse):
    """Validate every original row before projecting duplicate explanations.

    The coverage is over the set of selected adverse observations. An
    observation may have several *distinct* explanation rows with the same
    assessment (e.g. profitability and cash/capital context). Each row still
    has its own bound parent and up to four eligible references; joining them
    would lose provenance or exceed the existing wire limit. Exact semantic
    repetitions (including reference order only) are projected once. No
    conflicting assessment, missing risk, or unknown risk is admitted.
    """
    if not isinstance(assessment, dict) or set(assessment) != {'facets', 'risk_materiality'}:
        raise ValueError('business_assessment_required')
    facets = [r['facet'] for r in assessment['facets']]
    if len(set(facets)) != len(facets) or not set(facets) <= set(BUSINESS_FACETS):
        raise ValueError('core_business_facet_duplicate_or_unknown')
    risks = [r['observation_id'] for r in assessment['risk_materiality']]
    if set(risks) != set(adverse):
        raise ValueError('core_business_risk_coverage')
    for row in assessment['facets'] + assessment['risk_materiality']:
        refs = row['evidence_refs']
        if not 1 <= len(set(refs)) == len(refs) <= 4 or not set(refs) <= allowed:
            raise ValueError('core_business_context_ref')
        reason = row['reason']
        if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 230 or has_unbound_business_digits(reason):
            raise ValueError('core_business_reason_needs_qualitative_text')
    assessments, seen, explanations = {}, set(), []
    for row in assessment['risk_materiality']:
        oid, level = row['observation_id'], row['assessment']
        parent = observed[oid]['source_ref']
        if (parent not in row['evidence_refs'] or level not in RISK_ASSESSMENTS
                or (level == 'CURRENT_MATERIAL') != (adverse[oid] == 'ACTIVE_MATERIAL_RISK')):
            raise ValueError('core_business_risk_parent_or_materiality')
        other = set(row['evidence_refs']) - {parent}
        if (level == 'ORDINARY_BURDEN' and other and all(classes.get(ref) in {
                'MANAGEMENT_EXPLANATION', 'MANAGEMENT_OUTLOOK_OR_ESTIMATE'} for ref in other)):
            raise ValueError('management_only_risk_mitigation')
        if oid in assessments and assessments[oid] != level:
            raise ValueError('core_business_risk_assessment_conflict')
        assessments[oid] = level
        key = (oid, level, row['reason'], frozenset(row['evidence_refs']))
        if key not in seen:
            explanations.append(deepcopy(row))
            seen.add(key)
    return {'facets': deepcopy(assessment['facets']), 'risk_materiality': explanations}


def bounded_business_assessment_error(error):
    """Only known codes, never exception text, prompts or private inputs."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ValueError) and len(error.args) == 1 and type(error.args[0]) is str:
            if error.args[0] in BUSINESS_ASSESSMENT_ERROR_CODES:
                return error.args[0]
        error = error.__cause__
    return None
