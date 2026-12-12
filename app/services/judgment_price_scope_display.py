"""Describe the price scope of cited provider multiples without changing a decision.

The accepted context owns qualification and price equivalence. This module
only names that existing scope; it neither computes a multiple nor adds an
ENTRY or new-buyer veto.
"""

PREFIX = '경제 판단 가격 기준 · '
_LABELS = {'PER': 'PER', 'PBR': 'PBR', 'FORWARD_PE': 'fPER(FY1)'}


def presentation_line(context, output, *, completed_price_available):
    reference = context.get('provider_reference_context') or {}
    qualification = reference.get('economic_qualification') or {}
    if (reference.get('quote_basis_comparable') is not False
            or reference.get('ticker') != context.get('ticker')
            or reference.get('security_id') != context.get('security_id')
            or reference.get('run_id') != context.get('source_generation')
            or qualification.get('contract') != 'provider-valuation-economic-model-context-v1'):
        return None
    cited = set((output.get('valuation_context') or {}).get('valuation_evidence_refs', ()))
    facts = context.get('qualified_usable_valuation_facts') or {}
    selected = []
    for decision in qualification.get('decisions', ()):
        ref, metric = decision.get('fact_ref'), decision.get('metric')
        fact = facts.get(ref) or {}
        if (ref in cited and metric in _LABELS and decision.get('judgment_eligible') is True
                and decision.get('new_buyer_valuation_context_eligible') is True
                and decision.get('status') == 'JUDGMENT_ELIGIBLE'
                and decision.get('ticker') == context.get('ticker')
                and decision.get('security_id') == context.get('security_id')
                and decision.get('run_id') == context.get('source_generation')
                and fact.get('metric') == metric):
            selected.append(metric)
    if not selected:
        return None
    metrics = '·'.join(_LABELS[key] for key in _LABELS if key in selected)
    price = ('표시 완료종가와 제공 배수의 가격 기준 동등성 미확인'
             if completed_price_available else '완료종가 미확보·제공 배수와의 가격 기준 동등성 미확인')
    return (PREFIX + '공급자 배수(' + metrics + ')는 제공값 기준으로 해석 · '
            + price + ' · 현재 진입은 별도 가격·손익비 판단')
