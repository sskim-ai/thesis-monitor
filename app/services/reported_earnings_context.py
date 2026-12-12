"""Original reported earnings components, without a new earnings calculation.

The DART adapter uses the existing selected CFS occurrence/period owners. The
model guide indexes observations already admitted by their Source owner; it
does not add observations to a preserved Source or change their authority.
"""
from copy import deepcopy


DART_VERSION = 'DART_REPORTED_EARNINGS_CONTEXT_V1'
INDEX_VERSION = 'reported-earnings-reference-index-v1'
INDEX_KEY = 'earnings_reference_index'

# Exact standard concepts only. In particular, comprehensive income and
# balance-sheet minority interest are not profit attributable to minorities.
DART_CONCEPTS = {
    'income_before_tax': ('ifrs-full_profitlossbeforetax',),
    'income_tax_expense': ('ifrs-full_incometaxexpensecontinuingoperations',),
    'owners_parent_net_income': ('ifrs-full_profitlossattributabletoownersofparent',),
    'noncontrolling_net_income': ('ifrs-full_profitlossattributabletononcontrollinginterests',),
    'finance_income': ('ifrs-full_financeincome',),
    'finance_costs': ('ifrs-full_financecosts',),
}
COMPONENT_METRICS = {
    'OPERATING_RESULT': ('operating_income',),
    'PRETAX_RESULT': ('income_before_tax',),
    'FINANCE_COMPONENTS': ('finance_income', 'finance_costs'),
    'INCOME_TAX': ('income_tax_expense', 'income_tax_benefit'),
    'TOTAL_NET_INCOME': ('net_income',),
    'ATTRIBUTABLE_NET_INCOME': ('owners_parent_net_income', 'common_net_income',
                                'noncontrolling_net_income'),
    'WEIGHTED_SHARES': ('weighted_average_basic_shares', 'weighted_average_diluted_shares'),
    'REPORTED_EPS': ('basic_eps', 'diluted_eps'),
}
_NUMERIC_KINDS = frozenset(('REPORTED_COMPARISON', 'REPORTED_ABSOLUTE_CONTEXT_ONLY',
                          'REPORTED_OPERATING_CONTEXT_ONLY', 'REPORTED_EPS_CONTEXT_ONLY'))
_EXPLANATION_TOPICS = frozenset(('asset_remeasurement', 'loss_recognition',
                               'company_adjusted_earnings'))

GUIDANCE = '''Use earnings_reference_index to connect the supplied operating result,
pretax/finance/tax components, total and attributable net income, weighted shares,
and reported EPS. This is an index of original observation refs, not a reconciled
profit bridge or additional evidence. Follow each referenced row's own filing,
period, entity, statement scope, units, share class and basic/diluted basis. Keep
quarter and cumulative periods, continuing operations and total profit separate,
and distinguish a current filing's
comparative from a different filing vintage. A component's presence somewhere
in this input does not make it comparable to every other component.
When operating profit, total net income and EPS tell different stories, explain
the distinct observed levels and use only compatible reported components or
explicit issuer explanations to describe the difference. Finance income/costs
are a partial subset, not all nonoperating profit. Profit attributable to
noncontrolling owners is not the balance-sheet minority-interest balance or
comprehensive income. Read signed tax/finance amounts as reported. Do not derive
residual profit, tax rates, share counts, normalized EPS, or a reconstructed EPS
from these rows. A table association or an earnings-related excerpt alone does
not establish causation or recurrence. Disclose the particular unresolved link
when relevant, while preserving the operating strength or weakness that is
actually evidenced; do not substitute a list of missing fields for analysis.
Connect this assessment to the existing optional PER_SHARE/earnings-quality
facets and valuation-method explanation: distinguish reported earning power,
cyclical or unusual components and explicit conditional assumptions. An incomplete
bridge is not a universal veto on an otherwise supported conditional method;
it also cannot qualify a missing denominator. Cite original refs within existing
limits. Do not force a facet, valuation proposal, price, or investment conclusion.'''


def dart_observations(plan, filing, rows, raw_sha):
    """Copy same-filing current/prior amounts through existing context owners.

    No arithmetic, cumulative-to-quarter conversion, EPS substitution or new
    source request is performed. A missing or ambiguous exact concept stays
    absent. Other operating accounts and their margin bridge are untouched.
    """
    from app.services.bounded_financial_projection import field_record
    from app.services.dart_operating_quality import income_pairs
    from app.services.reported_filing_context import _registered_observations

    if plan.get('provider') != 'opendart' or plan.get('market') != 'kr':
        return []
    records = []
    for item in income_pairs(plan, filing, rows, DART_CONCEPTS):
        row, lineage = item['row'], item['lineage']
        witness = dict(source_document_id=filing['receipt_no'],
            source_document_type=filing['report_code'], filing_date=filing['receipt_date'],
            document=filing['report_name'], semantic=row['account_id'],
            account_name=row['account_nm'], source_column=item['column'],
            source_literal=item['source_literal'], occurrence_id=lineage['source_row_identity'],
            period_start=lineage['amount_period_start'], period_end=lineage['amount_period_end'],
            period_role=lineage['amount_period_type'], statement_basis='consolidated',
            currency='KRW', unit='KRW', unit_scale=1, selection_version=DART_VERSION,
            valuation_or_recurring_profit_eligible=False)
        record = field_record(plan, metric=item['metric'], value=item['value'], lineage=witness,
                              quality=[], raw_sha=raw_sha, role=item['role'])
        if record['context_eligible']:
            records.append(record)
    return _registered_observations(records, 'reported_operating', 'REPORTED_OPERATING_CONTEXT_ONLY')


def with_earnings_reference_index(economic):
    """Index original references without copying values or inventing a bridge."""
    result = deepcopy(economic)
    components = {name: [] for name in COMPONENT_METRICS}
    explanations = []
    for row in result.get('observations', ()):
        observation = row.get('observation')
        ref = row.get('ref_id')
        if not isinstance(observation, dict) or not isinstance(ref, str):
            continue
        if row.get('kind') in _NUMERIC_KINDS:
            for name, metrics in COMPONENT_METRICS.items():
                if observation.get('metric') in metrics and ref not in components[name]:
                    components[name].append(ref)
        if (row.get('kind') == 'FILING_EXCERPT_CONTEXT_ONLY'
                and _EXPLANATION_TOPICS.intersection(observation.get('evidence_topics', ()))):
            explanations.append(ref)
    present = {name: refs for name, refs in components.items() if refs}
    if present:
        result[INDEX_KEY] = dict(version=INDEX_VERSION,
            scope='ORIGINAL_REFS_ONLY_NOT_RECONCILIATION_OR_NEW_AUTHORITY',
            component_refs=present,
            components_not_supplied_in_model_observations=[name for name, refs in components.items() if not refs],
            related_filing_excerpt_refs=list(dict.fromkeys(explanations)))
    return result


def guidance_for(contexts):
    return GUIDANCE if any(row.get('economic_context', {}).get(INDEX_KEY, {}).get('version') == INDEX_VERSION
                           for row in contexts.values()) else None
