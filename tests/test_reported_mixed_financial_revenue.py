"""Financial group revenue must not use a single insurance line."""
import unittest

from app.services.bounded_financial_projection import _reported_field_occurrence


def row(concept, amount, *, label='', basis='CFS', statement='CIS'):
    return dict(account_id=concept, account_nm=label, thstrm_amount=str(amount),
                fs_div=basis, sj_div=statement, currency='KRW')


INS = 'ifrs-full_InsuranceRevenue'
NET_INT = 'ifrs-full_InterestRevenueExpense'
NET_FEE = 'ifrs-full_FeeAndCommissionIncomeExpense'


class ReportedMixedFinancialRevenueTests(unittest.TestCase):
    def setUp(self):
        self.ins = row(INS, 3212)
        self.interest = row(NET_INT, 3507)
        self.fee = row(NET_FEE, 1126)
        self.mixed = [self.ins, self.interest, self.fee]

    def test_mixed_insurance_line_is_not_group_revenue(self):
        result = _reported_field_occurrence({'CFS': self.mixed}, 'revenue')
        self.assertEqual(result.status, 'missing')
        self.assertIsNone(result.row)
        self.assertEqual(result.reason, 'mixed_financial_statement_insurance_revenue_not_total')

    def test_no_separate_company_substitution(self):
        result = _reported_field_occurrence({'CFS': self.mixed, 'OFS': [
            row('ifrs-full_Revenue', 100, basis='OFS')]}, 'revenue')
        self.assertIsNone(result.row)
        self.assertEqual(result.basis, 'CFS')

    def test_existing_insurance_extension_preserved(self):
        result = _reported_field_occurrence({'CFS': [self.ins, self.interest]}, 'revenue')
        self.assertEqual(result.status, 'selected')
        self.assertEqual(result.row, self.ins)

    def test_marker_in_other_statement_does_not_match(self):
        result = _reported_field_occurrence({'CFS': [self.ins, self.interest,
            row(NET_FEE, 1126, statement='CF')]}, 'revenue')
        self.assertEqual(result.row, self.ins)

    def test_true_total_alias_in_mixed_statement(self):
        total = row('dart_GroupOperatingRevenue', 10000, label='영업수익')
        result = _reported_field_occurrence({'CFS': self.mixed + [total]}, 'revenue')
        self.assertEqual(result.row, total)

    def test_ordinary_total_unchanged(self):
        total = row('ifrs-full_Revenue', 10000)
        result = _reported_field_occurrence({'CFS': [total]}, 'revenue')
        self.assertEqual(result.row, total)

    def test_operating_income_unaffected(self):
        profit = row('ifrs-full_ProfitLossFromOperatingActivities', 2367, label='영업이익')
        result = _reported_field_occurrence({'CFS': self.mixed + [profit]}, 'operating_income')
        self.assertEqual(result.row, profit)

    def test_ambiguous_insurance_rows_stay_unresolved(self):
        result = _reported_field_occurrence({'CFS': self.mixed + [row(INS, 2000)]}, 'revenue')
        self.assertEqual(result.status, 'ambiguous')
        self.assertIsNone(result.row)
