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
    'other_gains': ('dart_othergains',),
    'other_losses': ('dart_otherlosses',),
    'equity_method_profit_loss': (
        'ifrs-full_shareofprofitlossofassociatesandjointventuresaccountedforusingequitymethod',),
}
COMPONENT_METRICS = {
    'GROSS_PROFIT': ('gross_profit',),
    'OPERATING_EXPENSE_COMPONENTS': ('selling_general_administrative_expense', 'selling_general_admin_expense'),
    'OTHER_GAINS_LOSSES': ('other_gains', 'other_losses'),
    'EQUITY_METHOD_RESULT': ('equity_method_profit_loss',),
    'CASH_GENERATION': ('operating_cash_flow', 'operating_cashflow', 'cash_flow_net_income'),
    'OPERATING_BALANCE_CHANGES': ('operating_assets_liabilities_adjustment',),
    'OPERATING_BALANCES': ('inventory', 'current_trade_receivables', 'current_contract_assets',
                           'current_contract_liabilities'),
    'REINVESTMENT_OUTFLOWS': ('ppe_capex_cash_outflow', 'intangible_cash_acquisition'),
    'OPERATING_RESULT': ('operating_income',),
    'PRETAX_RESULT': ('income_before_tax', 'continuing_operations_before_tax'),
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
                               'company_adjusted_earnings', 'acquisition_timing',
                               'consolidation_scope'))

GUIDANCE = '''Use earnings_reference_index to connect the supplied gross profit,
reported expense components, operating result,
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
are a partial subset, not all nonoperating profit. Other gains, losses and
equity-method results may overlap broader subtotals. Read signs as filed.
Test cash conversion and reinvestment against same-period earnings when possible.
Contrast a quarter and cumulative cash flows as separate windows. Do not infer
a cash movement from a balance, assign all operating adjustments to inventory,
or label cash after selected acquisitions as complete free cash flow.
Profit attributable to
noncontrolling owners is not the balance-sheet minority-interest balance or
comprehensive income. Read signed tax/finance amounts as reported. Do not derive
residual profit, tax rates, share counts, normalized EPS, or a reconstructed EPS
from these rows. Gross profit less SG&A is not a reported operating-profit
subtotal. Acquisition completion and consolidation-start disclosures explain
the reporting scope, not organic growth, pro-forma comparability or an isolated
earnings contribution. Keep a completed transaction, pending transaction,
management expectation and hypothetical pro-forma statement distinct.
A table association or an earnings-related excerpt alone does
not establish causation or recurrence. Disclose the particular unresolved link
when relevant, while preserving the operating strength or weakness that is
actually evidenced; do not substitute a list of missing fields for analysis.
Connect this assessment to the existing optional PER_SHARE/earnings-quality
facets and valuation-method explanation: distinguish reported earning power,
cyclical or unusual components and explicit conditional assumptions. An incomplete
bridge is not a universal veto on an otherwise supported conditional method;
it also cannot qualify a missing denominator. Cite original refs within existing
limits. Do not force a facet, valuation proposal, price, or investment conclusion.'''


# Optional same-filing context; never another revenue/operating comparison owner.
# Existing projection rows and existing current context hashes take precedence.
SEC_EARNINGS_CONCEPTS = {
    'IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest':
        'continuing_operations_before_tax',
    'IncomeTaxExpenseBenefit': 'income_tax_expense',
    'NonoperatingIncomeExpense': 'non_operating_income_expense',
    'InterestExpenseNonoperating': 'interest_expense_nonoperating',
    'EquitySecuritiesFvNiGainLoss': 'equity_securities_gain_loss',
    'EquitySecuritiesFvNiRealizedGainLoss': 'equity_securities_realized_gain_loss',
    'EquitySecuritiesFvNiUnrealizedGainLoss': 'equity_securities_unrealized_gain_loss',
}
SEC_COMPONENTS = {
    'NONOPERATING_RESULT': ('non_operating_income_expense',),
    'NONOPERATING_INTEREST': ('interest_expense_nonoperating',),
    'EQUITY_SECURITY_GAINS': ('equity_securities_gain_loss', 'equity_securities_realized_gain_loss',
                              'equity_securities_unrealized_gain_loss'),
}
SEC_GUIDANCE = """Explain divergences between operating profit, pretax profit and net income
using the signed, same-period SEC observations where material. Contrast quarter and
year-to-date changes separately. Totals can contain the interest and investment
items, and realized/unrealized gains can be parts of the same total. Never add
overlapping rows, infer cash realization, label a gain automatically nonrecurring
or subtract it to manufacture adjusted earnings. Explain how reversal or persistence
would affect the defensibility of the reported EPS and carry the relevant refs
into the business assessment and valuation review."""

SEC_DURATION_CONCEPTS = {
    **SEC_EARNINGS_CONCEPTS,
    'GrossProfit': 'gross_profit',
    'ProfitLoss': 'net_income',
    'NetIncomeLoss': 'owners_parent_net_income',
    'SellingGeneralAndAdministrativeExpense': 'selling_general_administrative_expense',
    'NetCashProvidedByUsedInOperatingActivities': 'operating_cashflow',
    'PaymentsToAcquirePropertyPlantAndEquipment': 'ppe_capex_cash_outflow',
}
SEC_DURATION_SCOPE = 'SAME_FILING_DURATION_CONTEXT_ONLY'


def _duration_errors(item, filing, unit):
    from math import isfinite
    from app.services.sec_per_share_business_context import _period
    value = item.get('val')
    return (unit != 'USD' or item.get('accn') != filing['accessionNumber']
        or item.get('form') != filing['form'] or item.get('filed') != filing['filingDate']
        or not isinstance(item.get('fy'), int) or isinstance(item.get('fy'), bool)
        or _period(item) is None or not isinstance(value, (int, float))
        or isinstance(value, bool) or not isfinite(value)
        or any(item.get(k) for k in ('dimensions', 'segment', 'scenario', 'share_class')))


def sec_duration_context(plan, filing, payload, raw_sha, *, field_builder,
                         existing_fields, projection_fields, projection_sha256):
    """Append only missing exact amounts; preserve every existing row byte.

    Comparative metadata is attached to the new prior row, referring to the
    unchanged current row. It does not change canonical comparison_candidates,
    calculate growth/quarter values, or promote a valuation denominator.
    """
    from app.services.sec_per_share_business_context import _period, comparable_periods
    from app.services.unified_snapshot_contract import digest
    if (plan.get('provider') != 'sec_edgar' or plan.get('market') != 'us'
            or filing.get('form') not in ('10-Q', '10-K')):
        return [], []
    if str(payload.get('cik', '')).lstrip('0') != plan['issuer'].lstrip('0'):
        raise ValueError('issuer_mismatch')
    additions, denied = [], []
    for concept, metric in SEC_DURATION_CONCEPTS.items():
        groups = {}
        for unit, items in payload.get('facts', {}).get('us-gaap', {}).get(concept, {}).get('units', {}).items():
            for ordinal, item in enumerate(items):
                if item.get('accn') == filing['accessionNumber']:
                    groups.setdefault((item.get('start'), item.get('end'), unit), []).append((ordinal, item))
        for (start, end, unit), candidates in groups.items():
            if end != filing['reportDate']:
                continue
            same_period = lambda row: (row.get('metric') == metric
                and row.get('source_document_id') == filing['accessionNumber']
                and (row.get('period_start'), row.get('period_end')) == (start, end))
            # The canonical owner may have selected or denied this very period.
            # Neither its refs nor its decision are replaced by optional context.
            if any(same_period(row) for row in projection_fields):
                continue
            if len(candidates) != 1 or _duration_errors(candidates[0][1], filing, unit):
                denied.append(dict(metric=metric, reason='SEC_DURATION_CURRENT_OCCURRENCE_UNRESOLVED', period=[start, end]))
                continue
            ordinal, item = candidates[0]
            def record(source, index, role, *, comparison=None, period_role=None):
                lineage = dict(source_document_id=source['accn'], source_document_type=source['form'],
                    filing_date=source['filed'], occurrence_id=f'facts.us-gaap.{concept}.units.USD[{index}]',
                    semantic='us-gaap:' + concept, period_start=source['start'], period_end=source['end'],
                    period_role=period_role or _period(source)['period_role'], period_kind='duration',
                    statement_basis='sec_companyfacts_entity_wide', currency='USD', unit='USD', unit_scale=1,
                    exact_source_occurrence=deepcopy(source), fiscal_year=source['fy'], fiscal_period=source['fp'],
                    consolidation_explicitly_proven=False, accounting_standard='US-GAAP',
                    valuation_denominator_eligible=False, valuation_or_recurring_profit_eligible=False)
                if comparison is not None:
                    lineage['reported_duration_comparison'] = comparison
                return field_builder(plan, metric=metric, value=source['val'], lineage=lineage,
                    quality=[], raw_sha=raw_sha, role=role)
            originals = [row for row in existing_fields if same_period(row)]
            if originals:
                if (len(originals) != 1 or originals[0].get('context_eligible') is not True
                        or originals[0].get('quality_errors')
                        or originals[0].get('exact_source_occurrence') != item
                        or originals[0].get('semantic') != 'us-gaap:' + concept
                        or originals[0].get('unit') != unit or originals[0].get('raw_artifact_sha256') != raw_sha
                        or originals[0].get('normalized_hash') != digest({k: v for k, v in originals[0].items() if k != 'normalized_hash'})):
                    denied.append(dict(metric=metric, reason='SEC_DURATION_EXISTING_CURRENT_CONFLICT', period=[start, end]))
                    continue
                current = originals[0]
            else:
                current = record(item, ordinal, 'current')
                if not current['context_eligible']:
                    continue
                additions.append(current)
            prior_groups = [rows for (_, prior_end, prior_unit), rows in groups.items()
                            if prior_unit == unit and prior_end != end
                            and comparable_periods(item, rows[0][1])]
            if len(prior_groups) != 1 or len(prior_groups[0]) != 1:
                denied.append(dict(metric=metric, reason='SEC_DURATION_COMPARATIVE_ABSENT_OR_AMBIGUOUS', period=[start, end]))
                continue
            prior_ordinal, prior = prior_groups[0][0]
            if (_duration_errors(prior, filing, unit)
                    or any(prior.get(k) != item.get(k) for k in ('fy', 'fp', 'form', 'filed', 'accn'))):
                denied.append(dict(metric=metric, reason='SEC_DURATION_COMPARATIVE_METADATA_MISMATCH', period=[start, end]))
                continue
            comparison = dict(scope=SEC_DURATION_SCOPE, current_ref=current['normalized_hash'],
                financial_plan_sha256=digest(plan), original_projection_sha256=projection_sha256,
                comparison=comparable_periods(item, prior),
                valuation_denominator_eligible=False, direction_eligible=False)
            prior_row = record(prior, prior_ordinal, 'comparative', comparison=comparison,
                               period_role=current['period_role'])
            if prior_row['context_eligible']:
                additions.append(prior_row)
    return additions, denied


def verified_sec_duration_comparatives(view, stock):
    """Read the appended context pairs through the existing selected Source.

    This is field provenance, not a new source or authorization system. Current
    rows keep their prior hashes and values; their owner and raw binding anchor
    each extra comparative column.
    """
    from app.services.sec_per_share_business_context import comparable_periods
    from app.services.unified_snapshot_contract import digest
    owner, projection = view.get('selected_financial_owner') or {}, view.get('projection') or {}
    if (not projection or owner.get('owner_type') != 'direct_sec' or owner.get('bridge_receipt')
            or owner.get('monitored_security') != view.get('ticker')
            or owner.get('selected_projection_sha256') != digest(projection)):
        return []
    rows = stock.get('reported_absolute_context_fields', ())
    by_ref = {row.get('normalized_hash'): row for row in rows}
    verified = []
    for row in rows:
        proof = row.get('reported_duration_comparison')
        if not isinstance(proof, dict):
            continue
        try:
            current = by_ref[proof['current_ref']]
            original, prior = current['exact_source_occurrence'], row['exact_source_occurrence']
            concept = row['semantic'].removeprefix('us-gaap:')
            filing = dict(accessionNumber=row['source_document_id'], form=row['source_document_type'],
                          filingDate=row['filing_date'], reportDate=current['period_end'])
            same = ('ticker', 'canonical_company_id', 'canonical_security_id', 'provider_issuer_id',
                'source_provider', 'metric', 'semantic', 'currency', 'unit', 'unit_scale',
                'statement_basis', 'source_document_id', 'source_document_type', 'filing_date',
                'raw_artifact_sha256', 'period_role', 'period_kind')
            if (proof.get('scope') != SEC_DURATION_SCOPE
                    or proof.get('financial_plan_sha256') != projection.get('plan_sha256')
                    or proof.get('original_projection_sha256') != digest(projection)
                    or proof.get('valuation_denominator_eligible') is not False
                    or proof.get('direction_eligible') is not False
                    or any(row.get(k) != current.get(k) for k in same)
                    or row['ticker'] != view['ticker'] or row['provider_issuer_id'] != owner['issuer_identity']
                    or row['canonical_security_id'] != (view.get('valuation_view') or {}).get('security_id')
                    or row['source_provider'] != 'sec_edgar'
                    or row['semantic'] != 'us-gaap:' + concept or SEC_DURATION_CONCEPTS.get(concept) != row['metric']
                    or row['currency'] != 'USD' or row['unit'] != 'USD' or row['unit_scale'] != 1
                    or any(isinstance(r['unit_scale'], bool) or isinstance(r['value'], bool)
                           for r in (current, row))
                    or row['period_kind'] != 'duration' or row['statement_basis'] != 'sec_companyfacts_entity_wide'
                    or current['current_prior_role'] != 'current' or row['current_prior_role'] != 'comparative'
                    or any(r.get('context_eligible') is not True or r.get('quality_errors')
                           or r.get('direction_eligible') is not False or r.get('source_use') != 'ABSOLUTE_CONTEXT_ELIGIBLE'
                           or r['normalized_hash'] != digest({k: v for k, v in r.items() if k != 'normalized_hash'})
                           for r in (current, row))
                    or any(_duration_errors(item, filing, 'USD') for item in (original, prior))
                    or any(original.get(k) != prior.get(k) for k in ('fy', 'fp', 'form', 'filed', 'accn'))
                    or any((r['period_start'], r['period_end'], r['value']) != (item['start'], item['end'], item['val'])
                           for r, item in ((current, original), (row, prior)))
                    or proof.get('comparison') is None or proof['comparison'] != comparable_periods(original, prior)):
                continue
            verified.append(row)
        except (KeyError, TypeError, ValueError):
            continue
    return verified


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


def has_sec_earnings(economic):
    return any(r.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY'
               and isinstance(o := r.get('observation'), dict)
               and o.get('source_provider') == 'sec_edgar'
               and o.get('metric') in SEC_EARNINGS_CONCEPTS.values()
               for r in economic.get('observations', ()))


def with_earnings_reference_index(economic):
    """Index original references without copying values or inventing a bridge."""
    result = deepcopy(economic)
    metrics_by_group = dict(COMPONENT_METRICS)
    if has_sec_earnings(result):
        metrics_by_group.update(SEC_COMPONENTS)
    components = {name: [] for name in metrics_by_group}
    explanations = []
    for row in result.get('observations', ()):
        observation = row.get('observation')
        ref = row.get('ref_id')
        if not isinstance(observation, dict) or not isinstance(ref, str):
            continue
        if row.get('kind') in _NUMERIC_KINDS:
            for name, metrics in metrics_by_group.items():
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
    indexed = [row['economic_context'] for row in contexts.values()
               if row.get('economic_context', {}).get(INDEX_KEY, {}).get('version') == INDEX_VERSION]
    if indexed:
        return GUIDANCE + ('\n' + SEC_GUIDANCE if any(map(has_sec_earnings, indexed)) else '')
