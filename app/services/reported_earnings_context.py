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
                               'consolidation_scope', 'material_dividend', 'financing_maturity',
                               'discrete_tax', 'refund_or_rebate', 'customer_renewal',
                               'working_capital_timing', 'nonoperating_income_outlook'))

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

# Supplemental exact US-GAAP concepts. These preserve the amount/sign of the
# original tag, not a reconstruction of its cash-flow presentation, nor a
# recurring-profit estimate. Declared distributions and paid dividends differ.
from app.services.dart_financial_sector import SEC_CONCEPTS, SEC_VERSION

SEC_ADDITIONAL_DURATION_CONCEPTS = {
    **SEC_CONCEPTS,
    'IncreaseDecreaseInInventories': 'cashflow_inventory_increase_decrease',
    'IncreaseDecreaseInAccountsPayable': 'cashflow_accounts_payable_increase_decrease',
    'IncreaseDecreaseInOtherOperatingCapitalNet': 'cashflow_other_operating_assets_liabilities_net_increase_decrease',
    'InterestAndOtherIncome': 'interest_and_other_income',
    'InterestExpense': 'interest_expense',
    'InterestPaidNet': 'interest_paid_net',
    'IncomeTaxesPaid': 'income_taxes_paid',
    'DepreciationDepletionAndAmortization': 'depreciation_depletion_amortization',
    'ShareBasedCompensation': 'share_based_compensation_noncash',
    'OtherNoncashIncomeExpense': 'other_noncash_income_expense',
    'DividendsCash': 'cash_dividends_declared',
    'PaymentsOfDividends': 'cash_dividends_paid',
}
SEC_ADDITIONAL_DURATION_COMPONENTS = {
    'WORKING_CAPITAL_REPORTED_CHANGES': ('cashflow_inventory_increase_decrease',
        'cashflow_accounts_payable_increase_decrease',
        'cashflow_other_operating_assets_liabilities_net_increase_decrease'),
    'NONCASH_OPERATING_COMPONENTS': ('depreciation_depletion_amortization',
        'share_based_compensation_noncash', 'other_noncash_income_expense'),
    'INTEREST_REPORTED_COMPONENTS': ('interest_and_other_income', 'interest_expense',
        'interest_expense_nonoperating', 'interest_paid_net'),
    'TAX_EXPENSE_VS_CASH_PAID': ('income_tax_expense', 'income_taxes_paid'),
    'DISTRIBUTIONS_DECLARED_VS_PAID': ('cash_dividends_declared', 'cash_dividends_paid', 'dividends'),
}
SEC_BALANCE_COMPONENTS = {
    'BALANCE_SHEET_CAPITAL_COMPOSITION': ('assets', 'liabilities', 'stockholders_equity',
        'equity', 'cash_and_cash_equivalents', 'current_liabilities', 'dividends_payable_current',
        'debt_including_current', 'long_term_debt_current', 'long_term_debt_noncurrent',
        'operating_lease_liability_current', 'operating_lease_liability_noncurrent'),
    'BALANCE_SHEET_OPERATING_COMPONENTS': ('current_assets', 'current_liabilities', 'inventory',
        'accounts_payable_current'),
}
_SEC_BALANCE_TRIGGER_METRICS = frozenset(('dividends_payable_current', 'long_term_debt_current',
    'long_term_debt_noncurrent', 'accounts_payable_current', 'current_assets', 'current_liabilities',
    'operating_lease_liability_current', 'operating_lease_liability_noncurrent'))
SEC_ADDITIONAL_DURATION_GUIDANCE = (
    "Use the supplied exact SEC component refs to assess cash conversion, working-capital timing, "
    "financing and income quality. IncreaseDecreaseInInventories and IncreaseDecreaseInAccountsPayable "
    "are changes in the asset/liability, and IncreaseDecreaseInOtherOperatingCapitalNet is the change "
    "in operating assets net of liabilities; do not treat their raw tag signs as signed cash-flow "
    "contributions or sum/invert them to reconstruct operating cash flow. Noncash income/expense, "
    "depreciation and share-based compensation are not proof of cash receipt or recurrence. "
    "Interest and other income may overlap nonoperating components; interest paid and taxes paid are "
    "cash measures, distinct from accrued expense. Cash dividends declared can be paid or unpaid; "
    "total and ordinary dividends paid are cash outflows within their own reported periods, not proof of "
    "payment of every declaration. Do not add overlapping total and component distributions. Use reported issuer explanations to evaluate unusual events, not to fabricate "
    "normalized earnings or future cash flow.")
SEC_BALANCE_GUIDANCE = (
    "Use point-in-time balance refs on their exact dates. An earlier balance in the same filing is not "
    "a duration or necessarily a year-over-year comparison. A declared dividend payable is a distribution "
    "liability, distinct from interest-bearing debt and leases; do not assume all liabilities are debt, "
    "sum overlapping debt components, impute cash payments, or treat a distribution-driven equity decline "
    "as a permanent change in business returns. Use the original same-date and same-scope amounts with "
    "reported explanations; no change to any valuation denominator.")

SEC_DURATION_CONCEPTS = {
    **SEC_EARNINGS_CONCEPTS,
    **SEC_ADDITIONAL_DURATION_CONCEPTS,
    # The current ordinary-dividend cash outflow already belongs to the existing
    # context owner. Only add an exact same-filing comparative column, if valid.
    'PaymentsOfDividendsCommonStock': 'dividends',
    'GrossProfit': 'gross_profit',
    'ProfitLoss': 'net_income',
    'NetIncomeLoss': 'owners_parent_net_income',
    'SellingGeneralAndAdministrativeExpense': 'selling_general_administrative_expense',
    'NetCashProvidedByUsedInOperatingActivities': 'operating_cashflow',
    'PaymentsToAcquirePropertyPlantAndEquipment': 'ppe_capex_cash_outflow',
}
SEC_DURATION_SCOPE = 'SAME_FILING_DURATION_CONTEXT_ONLY'


def _duration_comparison(current, prior):
    """Existing comparisons, plus exactly paired 12-week first quarters.

    Some domestic 10-Q filers use twelve-week Q1 reporting. Do not change
    the general per-share/fiscal-period parser: this extension requires two
    exact same-filing, same-length Q1 columns, not a lone short duration.
    """
    from datetime import date
    from app.services.sec_per_share_business_context import comparable_periods
    existing = comparable_periods(current, prior)
    if existing is not None:
        return existing
    try:
        if (current['form'] != '10-Q' or current['fp'] != 'Q1'
                or not isinstance(current['fy'], int) or isinstance(current['fy'], bool)
                or not current['accn'] or not current['filed']
                or any(current[k] != prior[k] for k in ('fy', 'fp', 'form', 'filed', 'accn'))):
            return None
        cs, ce, ps, pe = [date.fromisoformat(r[k]) for r in (current, prior) for k in ('start', 'end')]
        if not (ps < pe < cs < ce
                and (ce - cs).days == (pe - ps).days == 83
                and (cs - ps).days == (ce - pe).days in (364, 371)
                and ce <= date.fromisoformat(current['filed'])):
            return None
        def period(start, end):
            return dict(period_role='reported_quarter_duration', period_start=start.isoformat(),
                        period_end=end.isoformat(), duration_days=84,
                        reporting_calendar='REPORTED_FISCAL_12_WEEK_Q1', fiscal_months=3)
        return dict(current=period(cs, ce), prior=period(ps, pe), cautions=[],
                    basis='SAME_FILING_SAME_REPORTED_PERIOD', normalized_growth_eligible=False)
    except (KeyError, TypeError, ValueError):
        return None


def _duration_errors(item, filing, unit, *, pair_period=None):
    from math import isfinite
    from app.services.sec_per_share_business_context import _period
    value = item.get('val')
    # The only nonstandard period must come from the paired comparison above,
    # and must bind to this precise source occurrence.
    paired_short_period = (isinstance(pair_period, dict)
        and pair_period.get('reporting_calendar') == 'REPORTED_FISCAL_12_WEEK_Q1'
        and pair_period.get('period_role') == 'reported_quarter_duration'
        and pair_period.get('duration_days') == 84
        and (pair_period.get('period_start'), pair_period.get('period_end')) ==
            (item.get('start'), item.get('end'))
        and item.get('form') == '10-Q' and item.get('fp') == 'Q1')
    return (unit != 'USD' or item.get('accn') != filing['accessionNumber']
        or item.get('form') != filing['form'] or item.get('filed') != filing['filingDate']
        or not isinstance(item.get('fy'), int) or isinstance(item.get('fy'), bool)
        or (_period(item) is None and not paired_short_period) or not isinstance(value, (int, float))
        or isinstance(value, bool) or not isfinite(value)
        or any(item.get(k) for k in ('dimensions', 'segment', 'scenario', 'share_class')))


def _additional_duration_occurrence_matches(row, item, concept):
    """Check the new context-only row against its precise raw occurrence."""
    from datetime import date
    import re
    try:
        # Source occurrence timestamps/identifiers are mandatory on the new
        # fields even if a generic reported period could otherwise be inferred.
        start, end, filed = (date.fromisoformat(item[key]) for key in ('start', 'end', 'filed'))
        return (start < end <= filed and row['metric'] == SEC_ADDITIONAL_DURATION_CONCEPTS[concept]
            and (concept not in SEC_CONCEPTS or row.get('selection_version') == SEC_VERSION)
            and row['semantic'] == 'us-gaap:' + concept
            and row['source_document_id'] == item['accn'] and bool(item['accn'])
            and row['source_document_type'] == item['form']
            and item['form'] in ('10-Q', '10-K') and row['formal_state'] == 'FORMAL'
            and row['filing_date'] == item['filed']
            and row['fiscal_year'] == item['fy'] and row['fiscal_period'] == item['fp']
            and row['period_start'] == item['start'] and row['period_end'] == item['end']
            and row['value'] == item['val'] and not isinstance(row['value'], bool)
            and row['period_kind'] == 'duration' and row['currency'] == row['unit'] == 'USD'
            and type(row['unit_scale']) is int and row['unit_scale'] == 1
            and row['statement_basis'] == 'sec_companyfacts_entity_wide'
            and row['context_eligible'] is True and not row['quality_errors']
            and row['source_use'] == 'ABSOLUTE_CONTEXT_ELIGIBLE'
            and row['direction_eligible'] is False
            and row['valuation_denominator_eligible'] is False
            and row['valuation_or_recurring_profit_eligible'] is False
            and row['source_provider'] == 'sec_edgar'
            and re.fullmatch(r'[0-9a-f]{64}', row['raw_artifact_sha256']) is not None
            and re.fullmatch(r'facts\.us-gaap\.' + re.escape(concept) + r'\.units\.USD\[[0-9]+\]',
                             row['occurrence_id']) is not None)
    except (KeyError, TypeError, ValueError):
        return False


def sec_duration_context(plan, filing, payload, raw_sha, *, field_builder,
                         existing_fields, projection_fields, projection_sha256):
    """Append only missing exact amounts; preserve every existing row byte.

    Comparative metadata is attached to the new prior row, referring to the
    unchanged current row. It does not change canonical comparison_candidates,
    calculate growth/quarter values, or promote a valuation denominator.
    """
    from app.services.sec_per_share_business_context import _period
    from app.services.unified_snapshot_contract import digest
    if (plan.get('provider') != 'sec_edgar' or plan.get('market') != 'us'
            or filing.get('form') not in ('10-Q', '10-K')):
        return [], []
    if str(payload.get('cik', '')).lstrip('0') != plan['issuer'].lstrip('0'):
        raise ValueError('issuer_mismatch')
    additions, denied = [], []
    # Exact current net interest and noninterest income together identify a
    # supported financial reporting model. Do not select generic interest
    # expense/provision alone, and do not infer a report from ticker/industry.
    sector_periods = []
    for concept in ('InterestIncomeExpenseNet', 'NoninterestIncome'):
        candidates = {}
        for item in payload.get('facts', {}).get('us-gaap', {}).get(concept, {}).get('units', {}).get('USD', ()):
            if item.get('accn') == filing['accessionNumber'] and item.get('end') == filing['reportDate']:
                candidates.setdefault((item.get('start'), item.get('end')), []).append(item)
        sector_periods.append({period for period, group in candidates.items()
                               if len(group) == 1 and not _duration_errors(group[0], filing, 'USD')})
    financial_periods = set.intersection(*sector_periods)
    for concept, metric in SEC_DURATION_CONCEPTS.items():
        groups = {}
        for unit, items in payload.get('facts', {}).get('us-gaap', {}).get(concept, {}).get('units', {}).items():
            for ordinal, item in enumerate(items):
                if item.get('accn') == filing['accessionNumber']:
                    groups.setdefault((item.get('start'), item.get('end'), unit), []).append((ordinal, item))
        for (start, end, unit), candidates in groups.items():
            if (end != filing['reportDate'] or concept in SEC_CONCEPTS
                    and (unit != 'USD' or (start, end) not in financial_periods)):
                continue
            same_period = lambda row: (row.get('metric') == metric
                and row.get('source_document_id') == filing['accessionNumber']
                and (row.get('period_start'), row.get('period_end')) == (start, end))
            # The canonical owner may have selected or denied this very period.
            # Neither its refs nor its decision are replaced by optional context.
            if any(same_period(row) for row in projection_fields):
                continue
            if len(candidates) != 1:
                denied.append(dict(metric=metric, reason='SEC_DURATION_CURRENT_OCCURRENCE_UNRESOLVED', period=[start, end]))
                continue
            ordinal, item = candidates[0]
            prior_groups = [rows for (_, prior_end, prior_unit), rows in groups.items()
                            if prior_unit == unit and prior_end != end
                            and _duration_comparison(item, rows[0][1])]
            short_pair = None
            if _period(item) is None and len(prior_groups) == 1 and len(prior_groups[0]) == 1:
                short_prior = prior_groups[0][0][1]
                comparison = _duration_comparison(item, short_prior)
                if (comparison is not None
                        and comparison['current']['reporting_calendar'] == 'REPORTED_FISCAL_12_WEEK_Q1'
                        and not _duration_errors(short_prior, filing, unit, pair_period=comparison['prior'])):
                    short_pair = comparison
            if _duration_errors(item, filing, unit, pair_period=short_pair and short_pair['current']):
                denied.append(dict(metric=metric, reason='SEC_DURATION_CURRENT_OCCURRENCE_UNRESOLVED', period=[start, end]))
                continue
            def record(source, index, role, *, comparison=None, period_role=None):
                lineage = dict(source_document_id=source['accn'], source_document_type=source['form'],
                    filing_date=source['filed'], occurrence_id=f'facts.us-gaap.{concept}.units.USD[{index}]',
                    semantic='us-gaap:' + concept, period_start=source['start'], period_end=source['end'],
                    period_role=period_role or _period(source)['period_role'], period_kind='duration',
                    statement_basis='sec_companyfacts_entity_wide', currency='USD', unit='USD', unit_scale=1,
                    exact_source_occurrence=deepcopy(source), fiscal_year=source['fy'], fiscal_period=source['fp'],
                    consolidation_explicitly_proven=False, accounting_standard='US-GAAP',
                    valuation_denominator_eligible=False, valuation_or_recurring_profit_eligible=False)
                if concept in SEC_CONCEPTS:
                    lineage['selection_version'] = SEC_VERSION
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
                if short_pair is not None and current['period_role'] != 'reported_quarter_duration':
                    denied.append(dict(metric=metric, reason='SEC_DURATION_EXISTING_CURRENT_CONFLICT', period=[start, end]))
                    continue
            else:
                current = record(item, ordinal, 'current',
                                 period_role=short_pair and short_pair['current']['period_role'])
                if not current['context_eligible']:
                    continue
            if (concept in SEC_ADDITIONAL_DURATION_CONCEPTS
                    and not _additional_duration_occurrence_matches(current, item, concept)):
                denied.append(dict(metric=metric, reason='SEC_ADDITIONAL_DURATION_OCCURRENCE_UNBOUND',
                                   period=[start, end]))
                continue
            if not originals:
                additions.append(current)
            if len(prior_groups) != 1 or len(prior_groups[0]) != 1:
                denied.append(dict(metric=metric, reason='SEC_DURATION_COMPARATIVE_ABSENT_OR_AMBIGUOUS', period=[start, end]))
                continue
            prior_ordinal, prior = prior_groups[0][0]
            if (_duration_errors(prior, filing, unit, pair_period=short_pair and short_pair['prior'])
                    or any(prior.get(k) != item.get(k) for k in ('fy', 'fp', 'form', 'filed', 'accn'))):
                denied.append(dict(metric=metric, reason='SEC_DURATION_COMPARATIVE_METADATA_MISMATCH', period=[start, end]))
                continue
            comparison = dict(scope=SEC_DURATION_SCOPE, current_ref=current['normalized_hash'],
                financial_plan_sha256=digest(plan), original_projection_sha256=projection_sha256,
                comparison=_duration_comparison(item, prior),
                valuation_denominator_eligible=False, direction_eligible=False)
            prior_row = record(prior, prior_ordinal, 'comparative', comparison=comparison,
                               period_role=current['period_role'])
            if prior_row['context_eligible']:
                if (concept in SEC_ADDITIONAL_DURATION_CONCEPTS
                        and not _additional_duration_occurrence_matches(prior_row, prior, concept)):
                    denied.append(dict(metric=metric, reason='SEC_ADDITIONAL_DURATION_OCCURRENCE_UNBOUND',
                                       period=[start, end]))
                    continue
                additions.append(prior_row)
    return additions, denied


def verified_sec_duration_comparatives(view, stock):
    """Read the appended context pairs through the existing selected Source.

    This is field provenance, not a new source or authorization system. Current
    rows keep their prior hashes and values; their owner and raw binding anchor
    each extra comparative column.
    """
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
            comparison = _duration_comparison(original, prior)
            short_pair = (comparison if comparison and
                          comparison['current']['reporting_calendar'] == 'REPORTED_FISCAL_12_WEEK_Q1' else None)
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
                    or (short_pair is not None and current['period_role'] != 'reported_quarter_duration')
                    or _duration_errors(original, filing, 'USD', pair_period=short_pair and short_pair['current'])
                    or _duration_errors(prior, filing, 'USD', pair_period=short_pair and short_pair['prior'])
                    or any(original.get(k) != prior.get(k) for k in ('fy', 'fp', 'form', 'filed', 'accn'))
                    or any((r['period_start'], r['period_end'], r['value']) != (item['start'], item['end'], item['val'])
                           for r, item in ((current, original), (row, prior)))
                    or comparison is None or proof.get('comparison') != comparison):
                continue
            if (concept in SEC_ADDITIONAL_DURATION_CONCEPTS
                    and (not _additional_duration_occurrence_matches(current, original, concept)
                         or not _additional_duration_occurrence_matches(row, prior, concept)
                         or current['period_role'] != comparison['current']['period_role']
                         or row['period_role'] != comparison['prior']['period_role'])):
                continue
            verified.append(row)
        except (KeyError, TypeError, ValueError):
            continue
    return verified


def verified_sec_additional_duration_current_refs(view, stock):
    """Use the selected source's existing provenance gates for new current refs.

    A normally recognized duration can stand alone. For a nonstandard 12-week
    Q1, the admitted exact prior column is mandatory, including its proof.
    Existing contextual metrics and the valuation/directional owners are not
    affected by this extra check.
    """
    from app.services.sec_per_share_business_context import _period
    from app.services.unified_snapshot_contract import digest
    owner, projection = view.get('selected_financial_owner') or {}, view.get('projection') or {}
    if (not projection or owner.get('owner_type') != 'direct_sec' or owner.get('bridge_receipt')
            or owner.get('monitored_security') != view.get('ticker')
            or owner.get('selected_projection_sha256') != digest(projection)):
        return set()
    paired = {r['reported_duration_comparison']['current_ref']:
              r['reported_duration_comparison']['comparison']['current']
              for r in verified_sec_duration_comparatives(view, stock)
              if r.get('metric') in SEC_ADDITIONAL_DURATION_CONCEPTS.values()}
    verified = set()
    for row in stock.get('reported_absolute_context_fields', ()):
        if (row.get('metric') not in SEC_ADDITIONAL_DURATION_CONCEPTS.values()
                or row.get('current_prior_role') != 'current'
                or row.get('reported_duration_comparison')):
            continue
        try:
            ref = row['normalized_hash']
            item = row['exact_source_occurrence']
            concept = row['semantic'].removeprefix('us-gaap:')
            filing = dict(accessionNumber=row['source_document_id'], form=row['source_document_type'],
                          filingDate=row['filing_date'], reportDate=row['period_end'])
            period = _period(item) or paired.get(ref)
            if (concept not in SEC_ADDITIONAL_DURATION_CONCEPTS
                    or row['ticker'] != view['ticker']
                    or row['provider_issuer_id'] != owner['issuer_identity']
                    or row['canonical_security_id'] != (view.get('valuation_view') or {}).get('security_id')
                    or ref != digest({k: v for k, v in row.items() if k != 'normalized_hash'})
                    or not _additional_duration_occurrence_matches(row, item, concept)
                    or not period or period['period_role'] != row['period_role']
                    or _duration_errors(item, filing, 'USD', pair_period=paired.get(ref))):
                continue
            verified.add(ref)
        except (KeyError, TypeError, ValueError, AttributeError):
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
    from app.services.dart_financial_sector import statement_observations
    return _registered_observations(records, 'reported_operating', 'REPORTED_OPERATING_CONTEXT_ONLY') + statement_observations(
        plan, filing, rows, raw_sha)


def _sec_observed_metrics(economic):
    return {o.get('metric') for r in economic.get('observations', ())
            if r.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY'
            and isinstance(o := r.get('observation'), dict)
            and o.get('source_provider') == 'sec_edgar' and isinstance(o.get('metric'), str)}


def has_sec_earnings(economic):
    # Enable existing reference-copy deduplication for the new exact context
    # rows as well; this saves wire bytes, not source ownership or authority.
    return bool(_sec_observed_metrics(economic).intersection(
        (*SEC_EARNINGS_CONCEPTS.values(), *SEC_ADDITIONAL_DURATION_CONCEPTS.values(),
         *_SEC_BALANCE_TRIGGER_METRICS)))


def with_earnings_reference_index(economic):
    """Index original references without copying values or inventing a bridge."""
    result = deepcopy(economic)
    metrics_by_group = dict(COMPONENT_METRICS)
    if has_sec_earnings(result):
        metrics_by_group.update(SEC_COMPONENTS)
    sec_metrics = _sec_observed_metrics(result)
    if sec_metrics.intersection(SEC_ADDITIONAL_DURATION_CONCEPTS.values()):
        metrics_by_group.update(SEC_ADDITIONAL_DURATION_COMPONENTS)
    if sec_metrics.intersection(_SEC_BALANCE_TRIGGER_METRICS):
        metrics_by_group.update(SEC_BALANCE_COMPONENTS)
    from app.services.dart_financial_sector import COMPONENTS as finance_components, has_financial_sector_context
    financial = has_financial_sector_context(result.get('observations', ()))
    if financial:
        metrics_by_group.update(finance_components)
    components = {name: [] for name in metrics_by_group}
    explanations = []
    for row in result.get('observations', ()):
        observation = row.get('observation')
        ref = row.get('ref_id')
        if not isinstance(observation, dict) or not isinstance(ref, str):
            continue
        if (row.get('kind') in _NUMERIC_KINDS or financial
                and row.get('kind') == 'DART_BUSINESS_METRIC_CONTEXT_ONLY'):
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
        text = GUIDANCE + ('\n' + SEC_GUIDANCE if any(map(has_sec_earnings, indexed)) else '')
        metrics = set().union(*map(_sec_observed_metrics, indexed))
        if metrics.intersection(SEC_ADDITIONAL_DURATION_CONCEPTS.values()):
            text += '\n' + SEC_ADDITIONAL_DURATION_GUIDANCE
        if metrics.intersection(_SEC_BALANCE_TRIGGER_METRICS):
            text += '\n' + SEC_BALANCE_GUIDANCE
        return text
