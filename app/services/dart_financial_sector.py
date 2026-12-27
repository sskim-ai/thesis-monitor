"""Exact, source-local finance-sector context; no new data or valuation authority."""

VERSION = 'DART_FINANCIAL_SECTOR_CONTEXT_V1'
SEC_VERSION = 'SEC_FINANCIAL_SECTOR_CONTEXT_V1'
SEC_CONCEPTS = {
    'InterestIncomeExpenseNet': 'net_interest_income',
    'NoninterestIncome': 'noninterest_income',
    'NoninterestExpense': 'noninterest_expense',
    'ProvisionForLoanLeaseAndOtherLosses': 'loan_lease_other_loss_provision',
    'ProvisionForCreditLosses': 'credit_loss_provision_reported',
}
STANDARD_CONCEPTS = {
    'net_interest_income': ('ifrs-full_interestrevenueexpense',),
    'net_fee_commission_income': ('ifrs-full_feeandcommissionincomeexpense',),
    'credit_loss_impairment_expense': (
        'ifrs-full_impairmentlossimpairmentgainandreversalofimpairmentlossdeterminedinaccordancewithifrs9',),
}
_PRE_PROVISION = 'pre_provision_operating_income'
_PRE_PROVISION_NAMES = ('신용손실충당금 반영전 영업이익', '신용손실충당금 반영 전 영업이익')
_OPERATING = ('ifrs-full_profitlossfromoperatingactivities', 'dart_operatingincomeloss')
KPI_METRICS = ('bank_net_interest_margin', 'bank_return_on_equity', 'nonperforming_loan_ratio',
               'regulatory_common_equity_tier1_ratio')
COMPONENTS = {
    'FINANCIAL_NET_INTEREST_AND_FEES': ('net_interest_income', 'net_fee_commission_income', 'noninterest_income', 'noninterest_expense'),
    'FINANCIAL_CREDIT_AND_PRE_PROVISION_PROFIT': ('credit_loss_impairment_expense', _PRE_PROVISION, 'loan_lease_other_loss_provision', 'credit_loss_provision_reported'),
    'FINANCIAL_CAPITAL_AND_ASSET_QUALITY': KPI_METRICS,
}
GUIDANCE = '''For the evidenced banking or financial-services operating model, begin
with reported net interest and net fee income, pre-provision operating income,
and credit-loss impairment when supplied. US-GAAP noninterest income is not
fee income; the separately tagged credit-loss provisions may overlap and must
not be summed or assumed to be a pre-provision subtotal. Compare same filing, entity, and
same fiscal duration; do not sum overlapping income components or subtotals.
A signed credit impairment may include reversals; keep its reported sign and
scope. Assess asset quality, regulatory capital and actual distribution capacity
before assigning sustainable earnings or return on equity. Capital and other
ratios for a named bank subsidiary are not the parent group's ratios. A regulatory
ROE may be annualized and a NIM may use an unspecified averaging window; a
reported-period label does not prove a stand-alone quarterly or cumulative
calculation. Do not derive capital ratios or normalized earnings from these
observations. Loans, deposits and financial-asset/liability movements are part
of the financial operating model: operating cash flow less equipment purchases
is NOT a proxy for distributable cash, recurring earning power or fair value.
For book-value economics prioritize sustainable attributable return, asset
quality, capital adequacy and payout constraints when evidenced. Keep missing
facts unresolved; these context observations confer no new direction, price,
valuation denominator or action authority.'''


def has_financial_sector_context(observations):
    """Use explicit selected source markers, not tickers, a sector label or cashflow."""
    return any(isinstance(r, dict) and isinstance(o := r.get('observation'), dict)
               and ((r.get('kind') in ('REPORTED_OPERATING_CONTEXT_ONLY', 'DART_BUSINESS_METRIC_CONTEXT_ONLY')
                     and o.get('selection_version') == VERSION)
                    or (r.get('kind') == 'REPORTED_ABSOLUTE_CONTEXT_ONLY'
                        and o.get('selection_version') == SEC_VERSION)
                    or (r.get('kind') == 'REPORTED_COMPARISON'
                        and o.get('metric') == 'bank_net_revenue'))
               for r in observations)


def statement_observations(plan, filing, rows, raw_sha):
    """Bind only selected CFS occurrences and signed reported quarter/annual pairs.

    IFRS-9 impairment alone is not evidence that an industrial issuer is a bank.
    Require net interest together with net fees or IFRS-9 impairment. An issuer-
    specific pre-provision subtotal may use only an exact financial line label,
    *and* must reconcile with the same reported operating result and impairment
    in both columns. We never synthesize a missing subtotal or a credit cost.
    """
    from app.services.dart_operating_quality import income_pairs
    from app.services.bounded_financial_projection import field_record
    from app.services.reported_filing_context import _registered_observations

    if plan.get('provider') != 'opendart' or plan.get('market') != 'kr':
        return []
    pairs = income_pairs(plan, filing, rows, {**STANDARD_CONCEPTS,
        _PRE_PROVISION: (), 'operating_income': _OPERATING},
        exact_aliases={_PRE_PROVISION: _PRE_PROVISION_NAMES})
    grouped = {m: {p['role']: p for p in pairs if p['metric'] == m}
               for m in (*STANDARD_CONCEPTS, _PRE_PROVISION, 'operating_income')}
    complete = {m for m, role in grouped.items() if set(role) == {'current', 'prior'}}
    if ('net_interest_income' not in complete or not complete.intersection(
            ('net_fee_commission_income', 'credit_loss_impairment_expense'))):
        return []
    proven = {m for m in STANDARD_CONCEPTS if m in complete}
    if {_PRE_PROVISION, 'operating_income', 'credit_loss_impairment_expense'} <= complete:
        coherent = True
        for role in ('current', 'prior'):
            items = [grouped[m][role] for m in (_PRE_PROVISION, 'operating_income', 'credit_loss_impairment_expense')]
            # Keep source columns/IS-vs-CIS and fiscal bounds equal. No mixing
            # an issuer-specific subtotal with a different period or statement.
            anchors = {(p['column'], p['row']['sj_div'], p['lineage']['amount_period_start'],
                       p['lineage']['amount_period_end'], p['lineage']['statement_basis']) for p in items}
            if len(anchors) != 1 or items[0]['value'] - items[2]['value'] != items[1]['value']:
                coherent = False
        if coherent:
            proven.add(_PRE_PROVISION)
    records = []
    for item in pairs:
        if item['metric'] not in proven:
            continue
        row, lin = item['row'], item['lineage']
        witness = dict(source_document_id=filing['receipt_no'], source_document_type=filing['report_code'],
            filing_date=filing['receipt_date'], document=filing['report_name'], semantic=row['account_id'],
            account_name=row['account_nm'], source_column=item['column'], source_literal=item['source_literal'],
            occurrence_id=lin['source_row_identity'], period_start=lin['amount_period_start'],
            period_end=lin['amount_period_end'], period_role=lin['amount_period_type'], statement_basis='consolidated',
            currency='KRW', unit='KRW', unit_scale=1, selection_version=VERSION,
            valuation_or_recurring_profit_eligible=False)
        rec = field_record(plan, metric=item['metric'], value=item['value'], lineage=witness,
                           quality=[], raw_sha=raw_sha, role=item['role'])
        if rec['context_eligible']:
            records.append(rec)
    # All new monetary rows are pairs; a partially denied registry pair is not
    # treated as a confirmed comparison.
    registered = _registered_observations(records, 'reported_operating', 'REPORTED_OPERATING_CONTEXT_ONLY')
    return [r for r in registered if {x['observation']['current_prior_role'] for x in registered
            if x['observation']['metric'] == r['observation']['metric']} == {'current', 'prior'}]
