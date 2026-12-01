"""Single balance owner added to the unchanged evidence/severity policy."""
from copy import deepcopy

from app.services.accepted_directional_balance_service import accepted_directional_balance
from scripts.m12ds_r3_policy import (  # noqa: F401
    CONTRACT, Effect, ADVERSE, observations, canonical_core,
    axis_capability, policy_audit, frozen_fact_fields, number, canonical_sha256,
)
from scripts import m12ds_r3_policy as r3


BUSINESS_FACETS = ('PROFIT_ENGINE', 'GROWTH_AND_CYCLE', 'EARNINGS_QUALITY', 'CASH_AND_CAPITAL', 'PER_SHARE')
RISK_ASSESSMENTS = ('CURRENT_MATERIAL', 'ORDINARY_BURDEN', 'UNRESOLVED')


def business_refs(economic, observed):
    financial_refs = {row['ref_id'] for row in economic['observations']
                      if row.get('kind') != 'REPORTED_EVENT_CONTEXT_ONLY'}
    return financial_refs | {o['source_ref'] for o in observed.values()}


def visible_business_assessment(assessment, visible):
    """A derived explanation needs every cited original, including counterevidence."""
    return {key: [deepcopy(row) for row in assessment[key] if set(row['evidence_refs']) <= visible]
            for key in ('facets', 'risk_materiality')}


def materialize_core(ticker, raw, metadata, authority, fact_fields=None, *, economic_context=None):
    core = r3.materialize_core(ticker, raw, metadata, authority, fact_fields)
    if economic_context is None:
        if 'business_assessment' in raw:
            raise ValueError('business_assessment_without_bound_context')
        return core
    assessment = raw.get('business_assessment')
    if not isinstance(assessment, dict) or set(assessment) != {'facets', 'risk_materiality'}:
        raise ValueError('business_assessment_required')
    observed = core['observations']
    allowed = business_refs(economic_context, observed)
    classes = {r['ref_id']: r['observation'].get('classification') for r in economic_context['observations']
               if isinstance(r['observation'], dict)}
    adverse = {oid: claim['materiality'] for claim in raw['claims'] if claim['effect'] in ADVERSE
               for oid in claim['observation_ids']}
    facets = [r['facet'] for r in assessment['facets']]
    if len(set(facets)) != len(facets) or not set(facets) <= set(BUSINESS_FACETS):
        raise ValueError('core_business_facet_duplicate_or_unknown')
    risks = [r['observation_id'] for r in assessment['risk_materiality']]
    if len(set(risks)) != len(risks) or set(risks) != set(adverse):
        raise ValueError('core_business_risk_coverage')
    for row in assessment['facets'] + assessment['risk_materiality']:
        refs = row['evidence_refs']
        if not 1 <= len(set(refs)) == len(refs) <= 4 or not set(refs) <= allowed:
            raise ValueError('core_business_context_ref')
        # The original observations own all values, units and periods. The model supplies interpretation.
        reason = row['reason']
        if not isinstance(reason, str) or not 0 < len(reason.strip()) <= 230 or any(c.isdigit() for c in reason):
            raise ValueError('core_business_reason_needs_qualitative_text')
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
    core['business_assessment'] = deepcopy(assessment)
    return core


def validate_decision(row, cap, ranges):
    receipt = r3.validate_decision(row,cap,ranges)
    try:
        accepted_directional_balance(row['directional_buy_score'],row['overall_direction'])
    except (ValueError, TypeError):
        receipt['errors'].append('canonical_direction_balance_invalid')
    receipt['status'] = 'FAIL' if receipt['errors'] else 'PASS'
    return receipt
