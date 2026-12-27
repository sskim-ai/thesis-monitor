"""Deterministic display of already admitted material financial observations.

This is deliberately not another fact owner. Only the frozen BUSINESS_CORE
context is used; no model, Source lookup, valuation, net-debt or payout
calculation is performed. Reported duration and point-in-time columns never
share a comparison label or become a cash-flow measurement by subtraction.
"""
from __future__ import annotations

from datetime import date

from app.services.investor_report_data import (
    _mapping, _rows, _number, _period, _matches_duration_pair,
)

# Bounded, cross-issuer display vocabulary. Statement ownership stays upstream.
_SEC_DURATION = {
    'cash_dividends_declared': '보고기간 배당 결의액',
    'cash_dividends_paid': '보고기간 현금 배당 지급액',
    'interest_expense': '이자비용',
    'interest_and_other_income': '이자 및 기타수익',
    'income_tax_expense': '법인세비용',
    'income_taxes_paid': '현금 법인세 납부액',
    'share_repurchases': '자사주 취득 지출',
    'net_interest_income': '순이자이익',
    'noninterest_income': '비이자수익',
    'noninterest_expense': '비이자비용',
    'loan_lease_other_loss_provision': '대출·리스 등 손실충당금 전입액',
    'credit_loss_provision_reported': '신용손실충당금 전입액 (공시)',
}
_SEC_BALANCE = {
    'dividends_payable_current': '기말 미지급 배당금',
    'cash_and_cash_equivalents': '기말 현금 및 현금성자산',
    'long_term_debt_current': '장기차입금 유동분',
    'long_term_debt_noncurrent': '비유동 장기차입금',
    'accounts_payable_current': '기말 매입채무',
    'operating_lease_liability_noncurrent': '비유동 운용리스부채',
}
_SEC_SEMANTICS = {
    'cash_dividends_declared': 'DividendsCash', 'cash_dividends_paid': 'PaymentsOfDividends',
    'interest_expense': 'InterestExpense', 'interest_and_other_income': 'InterestAndOtherIncome',
    'income_tax_expense': 'IncomeTaxExpenseBenefit', 'income_taxes_paid': 'IncomeTaxesPaid',
    'share_repurchases': 'PaymentsForRepurchaseOfCommonStock',
    'dividends_payable_current': 'DividendsPayableCurrent',
    'cash_and_cash_equivalents': 'CashAndCashEquivalentsAtCarryingValue',
    'long_term_debt_current': 'LongTermDebtCurrent', 'long_term_debt_noncurrent': 'LongTermDebtNoncurrent',
    'accounts_payable_current': 'AccountsPayableCurrent',
    'operating_lease_liability_noncurrent': 'OperatingLeaseLiabilityNoncurrent',
    'net_interest_income': 'InterestIncomeExpenseNet', 'noninterest_income': 'NoninterestIncome',
    'noninterest_expense': 'NoninterestExpense', 'loan_lease_other_loss_provision': 'ProvisionForLoanLeaseAndOtherLosses',
    'credit_loss_provision_reported': 'ProvisionForCreditLosses',
}
_SEC_BANK_METRICS = ('net_interest_income', 'noninterest_income', 'noninterest_expense',
                     'loan_lease_other_loss_provision', 'credit_loss_provision_reported')
_DURATION_ROLES = ('reported_quarter_duration', 'full_year', 'year_to_date_cumulative')
_ORDER = ('cash_dividends_declared', 'cash_dividends_paid', 'dividends_payable_current',
          'cash_and_cash_equivalents', 'long_term_debt_current', 'long_term_debt_noncurrent',
          'accounts_payable_current', 'operating_lease_liability_noncurrent', 'interest_expense',
          'interest_and_other_income', 'income_tax_expense', 'income_taxes_paid', 'share_repurchases',
          *_SEC_BANK_METRICS)
_DART_BANK_DURATION = {
    'net_interest_income': '순이자이익',
    'net_fee_commission_income': '순수수료손익',
    'credit_loss_impairment_expense': '신용손실충당금 전입액',
    'pre_provision_operating_income': '충당금 반영 전 영업이익',
}
_DART_BANK_RATIOS = {
    'regulatory_common_equity_tier1_ratio': '보통주자본비율(CET1)',
    'nonperforming_loan_ratio': '고정이하여신비율',
    'bank_net_interest_margin': '명목순이자마진(NIM)',
    'bank_return_on_equity': '자기자본순이익률(ROE)',
}
_DART_LABEL_RATIOS = ('bank_net_interest_margin', 'bank_return_on_equity')
_SCOPE = 'REPORTED_CONTEXT_NOT_NEW_VALUATION_OR_DECISION'


def _day(value):
    try:
        return date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def _valid_observation(row, metric, *, role):
    """Use formal admitted SEC observations, not excerpts or vendor estimates."""
    o = _mapping(row.get('observation'))
    start, end = _day(o.get('period_start')), _day(o.get('period_end'))
    filed = _day(o.get('filing_date'))
    if (row.get('kind') != 'REPORTED_ABSOLUTE_CONTEXT_ONLY'
            or not isinstance(row.get('ref_id'), str) or not row['ref_id']
            or o.get('metric') != metric or not _number(o.get('value'))
            or o.get('formal_state') != 'FORMAL' or o.get('source_provider') != 'sec_edgar'
            or o.get('statement_basis') != 'sec_companyfacts_entity_wide'
            or o.get('unit') != 'USD' or o.get('currency') != 'USD'
            or o.get('semantic') != 'us-gaap:' + _SEC_SEMANTICS[metric]
            or not isinstance(o.get('source_document_id'), str) or not o['source_document_id']
            or not start or not end or not filed or end > filed
            or row.get('as_of') != o.get('period_end')
            or o.get('current_prior_role') not in role):
        return False
    if metric in _SEC_BANK_METRICS and o.get('selection_version') != 'SEC_FINANCIAL_SECTOR_CONTEXT_V1':
        return False
    if metric in _SEC_BALANCE:
        return start == end and o.get('period_kind') == 'instant' and o.get('period_role') == 'point_in_time'
    return start < end and o.get('period_kind') == 'duration' and o.get('period_role') in _DURATION_ROLES


def _same_basis(a, b):
    return all(a.get(k) == b.get(k) for k in ('metric', 'semantic', 'unit', 'currency',
        'source_document_id', 'source_provider', 'statement_basis', 'period_kind', 'period_role', 'filing_date',
        'provider_issuer_id'))


def _reported_prior(metric, current_row, priors, relationships):
    current = current_row['observation']
    valid = [r for r in priors if _valid_observation(r, metric, role={'prior', 'comparative'})
             and _same_basis(current, r['observation'])]
    if len(valid) != 1:
        return None
    prior_row, = valid
    prior = prior_row['observation']
    cr, pr = current_row['ref_id'], prior_row['ref_id']
    if cr == pr or current['period_end'] <= prior['period_end']:
        return None
    if metric in _SEC_BALANCE:
        proof = _mapping(prior.get('reported_balance_comparison'))
        dates = _mapping(proof.get('comparison'))
        if (proof.get('scope') != 'SAME_FILING_EARLIER_BALANCE_CONTEXT_ONLY'
                or proof.get('current_ref') != cr
                or proof.get('direction_eligible') is not False
                or proof.get('valuation_denominator_eligible') is not False
                or dates.get('current_as_of') != current['period_end']
                or dates.get('earlier_as_of') != prior['period_end']):
            return None
    else:
        proofs = [r for r in relationships if isinstance(r, dict)
            and r.get('kind') == 'REPORTED_DURATION_COMPARISON_CONTEXT_ONLY'
            and r.get('source_refs') == [cr, pr]]
        if len(proofs) != 1 or not _matches_duration_pair(proofs[0], metric, current, prior):
            return None
    return prior_row


def _value(o):
    divisor, display_unit = {"USD": (1_000_000, "백만 USD"), "KRW": (100_000_000, "억원"),
                            "pct": (1, "%")}[o['unit']]
    period = _period(o)
    if period.get('role') == 'reported_period_label_only':
        period['label'] = o['column_header']
    elif period.get('start') == period.get('end'):
        period['label'] = period['end']
    return {'value': o['value'], 'display_value': o['value'] / divisor,
            'display_unit': display_unit, 'period': period, 'label': period['label']}


def _record(metric, label, row, prior, comparison_kind, *, provider, subject=None):
    o = row['observation']
    return {'metric': metric, 'label': label, 'basis': o['statement_basis'], 'provider': provider,
            'unit': o['unit'], 'source_document_id': o['source_document_id'], 'filing_date': o['filing_date'],
            'source_ref': row['ref_id'], 'source_refs': [row['ref_id']] + ([prior['ref_id']] if prior else []),
            'current': _value(o), 'previous': _value(prior['observation']) if prior else None,
            'comparison_kind': comparison_kind, 'scope': _SCOPE,
            **({'subject': subject, 'notes': list(o.get('notes') or ())} if subject else {})}


def _dart_bank_rows(observations):
    """Display admitted bank-specific fields, retaining consolidated/subject scope."""
    durations = {}
    ratios = {}
    for row in observations:
        o = _mapping(row.get('observation'))
        metric = o.get('metric')
        start, end, filed = map(_day, (o.get('period_start'), o.get('period_end'), o.get('filing_date')))
        if (not start or not end or not filed or filed < end or row.get('as_of') != o.get('period_end')
                or not isinstance(row.get('ref_id'), str) or not row['ref_id']
                or not isinstance(o.get('source_document_id'), str) or not o['source_document_id']
                or not _number(o.get('value'))):
            continue
        if (metric in _DART_BANK_DURATION and row.get('kind') == 'REPORTED_OPERATING_CONTEXT_ONLY'
                and o.get('selection_version') == 'DART_FINANCIAL_SECTOR_CONTEXT_V1'
                and o.get('currency') == 'KRW' and o.get('unit') == 'KRW'
                and o.get('statement_basis') == 'consolidated' and start < end
                and o.get('period_role') == 'single_quarter' and o.get('semantic')
                and (o.get('current_prior_role'), o.get('source_column')) in {
                    ('current', 'thstrm_amount'), ('prior', 'frmtrm_q_amount')}):
            durations.setdefault(metric, []).append(row)
        if (metric in _DART_BANK_RATIOS and row.get('kind') == 'DART_BUSINESS_METRIC_CONTEXT_ONLY'
                and o.get('classification') == 'REPORTED_TABLE_VALUE'
                and (o.get('current_prior_role') in ('current', 'prior', 'comparative')
                     or (o.get('current_prior_role') == 'historical' and metric != 'regulatory_common_equity_tier1_ratio'
                         and o.get('selection_version') == 'DART_FINANCIAL_SECTOR_CONTEXT_V1'))
                and o.get('unit') == 'pct'
                and o.get('statement_basis') == 'business_section' and start == end
                and (metric == 'regulatory_common_equity_tier1_ratio'
                     or o.get('selection_version') == 'DART_FINANCIAL_SECTOR_CONTEXT_V1')
                and ((metric not in _DART_LABEL_RATIOS and o.get('period_role') == 'point_in_time') or
                     (metric in _DART_LABEL_RATIOS and o.get('period_role') == 'reported_period_label_only'
                      and isinstance(o.get('column_header'), str) and o['column_header']))
                and isinstance(o.get('subject'), str)
                and o['subject']):
            ratios.setdefault((metric, o['subject']), []).append(row)
    result = []
    for metric, label in _DART_BANK_DURATION.items():
        rows = durations.get(metric, [])
        current = [r for r in rows if r['observation']['current_prior_role'] == 'current']
        if len(current) != 1:
            continue
        row, = current
        o = row['observation']
        prior = [r for r in rows if r['observation']['current_prior_role'] == 'prior'
                 and _same_basis(o, r['observation']) and r['ref_id'] != row['ref_id']
                 and o['period_start'] > r['observation']['period_end']]
        # A same-file comparative column must match the current consolidated
        # semantic and reported quarter; it is not selected by proximity.
        previous = prior[0] if len(prior) == 1 else None
        result.append(_record(metric, label, row, previous, 'SAME_FILING_REPORTED_DURATION'
                              if previous else None, provider='opendart'))
    for key in sorted(ratios):
        rows = ratios[key]
        current = [r for r in rows if r['observation']['current_prior_role'] == 'current']
        if len(current) == 1:
            row, = current
            o = row['observation']
            metric, subject = key
            prior = [r for r in rows if r['observation']['current_prior_role'] != 'current'
                     and _same_basis(o, r['observation']) and r['ref_id'] != row['ref_id']
                     and o['period_end'] > r['observation']['period_end']]
            previous = prior[0] if len(prior) == 1 else None
            comparison_kind = ('EARLIER_REPORTED_LABEL' if metric in _DART_LABEL_RATIOS
                               else 'EARLIER_REPORTED_BALANCE') if previous else None
            result.append(_record(metric, _DART_BANK_RATIOS[metric], row, previous, comparison_kind,
                                  provider='opendart', subject=subject))
    return result


def project_material_financials(core_input, ticker):
    """Project a small ordered set of admitted actual facts for a fresh render."""
    core = _mapping(core_input)
    if not ticker or core.get('ticker') != ticker:
        return []
    economic = _mapping(core.get('economic_context'))
    observations = [r for r in _rows(economic.get('observations')) if isinstance(r, dict)]
    relationships = _rows(economic.get('relationships'))
    results = []
    for metric in _ORDER:
        rows = [r for r in observations if _mapping(r.get('observation')).get('metric') == metric]
        point_in_time = metric in _SEC_BALANCE
        # A Q2/Q3 filing may contain both standalone and cumulative amounts.
        # Keep each proven period rather than suppressing or merging them.
        for period_role in ('point_in_time',) if point_in_time else _DURATION_ROLES:
            current = [r for r in rows if _valid_observation(r, metric, role={'current'})
                       and r['observation']['period_role'] == period_role]
            if len(current) != 1:
                continue
            row, = current
            o = row['observation']
            prior = _reported_prior(metric, row, rows, relationships)
            results.append(_record(metric, (_SEC_BALANCE if point_in_time else _SEC_DURATION)[metric],
                                   row, prior, ('EARLIER_REPORTED_BALANCE' if point_in_time else
                                   'SAME_FILING_REPORTED_DURATION') if prior else None, provider=o['source_provider']))
    return results + _dart_bank_rows(observations)
