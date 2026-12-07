"""Single balance owner added to the unchanged evidence/severity policy."""
from copy import deepcopy

from app.services.accepted_directional_balance_service import accepted_directional_balance
from scripts.m12ds_r3_policy import (  # noqa: F401
    CONTRACT, Effect, ADVERSE, observations, canonical_core,
    axis_capability, policy_audit, frozen_fact_fields, number, canonical_sha256,
)
from scripts import m12ds_r3_policy as r3

from app.services.core_business_risk_explanations import (  # noqa: F401
    BUSINESS_FACETS, RISK_ASSESSMENTS, selected_adverse_materiality, validate_business_assessment,
)


def business_refs(economic, observed):
    financial_refs = {row['ref_id'] for row in economic['observations']
                      if row.get('kind') != 'REPORTED_EVENT_CONTEXT_ONLY'
                      and not (isinstance(row.get('observation'), dict)
                               and row['observation'].get('classification') == 'SOURCE_SELECTION_DIAGNOSTIC')}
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
    adverse = selected_adverse_materiality(raw['claims'], ADVERSE)
    core['business_assessment'] = validate_business_assessment(assessment, observed=observed,
        allowed=allowed, classes=classes, adverse=adverse)
    return core


def validate_decision(row, cap, ranges):
    receipt = r3.validate_decision(row,cap,ranges)
    try:
        accepted_directional_balance(row['directional_buy_score'],row['overall_direction'])
    except (ValueError, TypeError):
        receipt['errors'].append('canonical_direction_balance_invalid')
    receipt['status'] = 'FAIL' if receipt['errors'] else 'PASS'
    return receipt
