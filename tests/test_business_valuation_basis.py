import copy
import unittest

from app.services.business_valuation_basis import (
    build_basis_review, MAX_BYTES, _bytes,
)


def entry(metric, value, *, role='single_quarter', position='current',
          start='2026-07-01', end='2026-09-30', doc='filing-1',
          currency='KRW', basis='consolidated', unit=None,
          identity=None, kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', **more):
    original = identity or ':'.join((metric, role, position, doc, currency, basis))
    observation = dict(metric=metric, value=value, period_role=role,
        current_prior_role=position, period_start=start, period_end=end,
        source_document_id=doc, currency=currency, statement_basis=basis,
        unit=unit or currency, semantic='reported:' + metric, **more)
    return dict(ref_id='source-business:' + original, role='BUSINESS_CONTEXT',
        source_refs=[original], observation=dict(ref_id=original, kind=kind,
                                                observation=observation))


def compare(metric, current, prior):
    result = entry(metric, 1, kind='REPORTED_COMPARISON')
    result['observation']['observation'].update(
        current_value=current, prior_comparable_value=prior,
        period_type='single_quarter', source_receipt='filing-1',
        prior_period_start='2025-07-01', prior_period_end='2025-09-30')
    return result


def group_ratios(rows):
    review = build_basis_review(rows, {})
    return {} if not review else review['groups'][0]['ratios']


class BusinessBasisTests(unittest.TestCase):
    def test_exact_period_margins_and_sources(self):
        rows = [compare('revenue', 100, 80), compare('operating_income', 20, 8),
                entry('gross_profit', 32), entry('gross_profit', 24, position='prior',
                                                 start='2025-07-01', end='2025-09-30')]
        copy_rows = copy.deepcopy(rows)
        result = build_basis_review(rows, {})['groups'][0]
        self.assertEqual(result['ratios']['gross_profit_to_revenue_pct'], [32., 30.])
        self.assertEqual(result['ratios']['operating_income_to_revenue_pct'], [20., 10.])
        self.assertEqual(result['period'], ['2026-07-01', '2026-09-30'])
        self.assertEqual(result['prior_period'], ['2025-07-01', '2025-09-30'])
        self.assertEqual(result['operand_refs']['gross_profit'], [rows[2]['ref_id'],rows[3]['ref_id']])
        self.assertEqual(rows, copy_rows)

    def test_mismatch_rejected(self):
        rv = compare('revenue', 100, 80)
        for kwargs in (dict(currency='USD'), dict(unit='USD'), dict(doc='other'),
                       dict(basis='sec_companyfacts_entity_wide'),
                       dict(role='year_to_date_cumulative', start='2026-01-01'),
                       dict(start='2026-06-30'), dict(end='2026-09-29'),
                       dict(kind='REPORTED_SEGMENT_CONTEXT_ONLY'),
                       dict(formal_state='PRELIMINARY')):
            with self.subTest(kwargs=kwargs):
                self.assertIsNone(build_basis_review([rv, entry('gross_profit', 32, **kwargs)], {}))

    def test_no_prior_period_inference(self):
        rows = [compare('revenue', 100,80), entry('gross_profit',40),
                entry('gross_profit',30, position='prior', start='2025-07-02',end='2025-09-30')]
        self.assertEqual(group_ratios(rows)['gross_profit_to_revenue_pct'],[40.])

    def test_conflicting_duplicates(self):
        rows = [compare('revenue',100,80), entry('gross_profit', 32),
                entry('gross_profit',33,identity='alternate')]
        self.assertIsNone(build_basis_review(rows,{}))

    def test_same_row_duplicate_stays_one(self):
        row = entry('gross_profit',32)
        rows=[compare('revenue',100,80), row, copy.deepcopy(row)]
        self.assertEqual(group_ratios(rows)['gross_profit_to_revenue_pct'],[32.])

    def test_no_unknown_refs_nonnumeric_or_leaking_fields(self):
        for v in [True, float('inf'), float('NaN'), 'bad', 1e1000, '1e1000000000', '1e-1000000000']:
            self.assertIsNone(build_basis_review([compare('revenue',100,80),
                                                 entry('gross_profit', v)], {}))
        row = entry('gross_profit',32)
        row['source_refs']=['wrong']
        self.assertIsNone(build_basis_review([compare('revenue',100,80), row],{}))
        row = entry('gross_profit',32, current_price=12345678, forecast_eps=999)
        result = build_basis_review([compare('revenue',100,80),row],{})
        self.assertNotIn('12345678',str(result))
        self.assertNotIn('forecast_eps',str(result))

    def test_zero_and_negative_denominator(self):
        for val in (0,-1):
            self.assertIsNone(build_basis_review([compare('revenue',val,80),entry('gross_profit',32)],{}))
        self.assertEqual(group_ratios([compare('revenue',100,80),compare('operating_income',-20,8)])
                         ['operating_income_to_revenue_pct'],[-20.,10.])

    def test_same_duration_cash_not_quarter_income(self):
        yd = dict(role='year_to_date_cumulative',start='2026-01-01')
        rows=[entry('operating_cash_flow',40,**yd),entry('net_income',10),
              entry('ppe_capex_cash_outflow',12,**yd)]
        self.assertEqual(group_ratios(rows),{'ppe_cash_payment_to_ocf_pct':[30.]})
        rows.append(entry('net_income',20,**yd))
        self.assertIn('ocf_to_total_net_income_pct',group_ratios(rows))
        rows[0]['observation']['observation']['value']=-40
        self.assertNotIn('ppe_cash_payment_to_ocf_pct',group_ratios(rows))

    def test_original_growth_only_same_filing_and_positive_base(self):
        row = compare('revenue', 100, 80)
        self.assertIsNone(build_basis_review([row],{}))
        row['observation']['observation']['growth_pct'] = 25
        self.assertEqual(group_ratios([row]), {'revenue_reported_change_pct':[25.]})
        row['observation']['observation']['growth_pct'] = 30
        self.assertIsNone(build_basis_review([row],{}))

    def test_foreign_currency_ratios_not_fx_or_traded_basis(self):
        for currency in ('TWD','CNY'):
            rows = [compare('revenue',100,80),compare('operating_income',20,8)]
            for row in rows:
                row['observation']['observation']['currency'] = currency
            result = build_basis_review(rows,{})['groups'][0]
            self.assertEqual(result['currency'],currency)
            self.assertEqual(result['ratios']['operating_income_to_revenue_pct'],[20.,10.])
            self.assertNotIn('price',str(result))

    def test_instant_basis(self):
        t=dict(role='point_in_time',start='2026-09-30')
        rows=[entry('assets',100,**t),entry('liabilities',30,**t)]
        self.assertEqual(group_ratios(rows),{'liabilities_to_assets_pct':[30.]})
        rows[1]['observation']['observation']['period_start']='2026-09-29'
        self.assertIsNone(build_basis_review(rows,{}))

    def test_same_house_following_only(self):
        visible=dict(subject=dict(currency='KRW'),following_eps=dict(source_kind='KIS_HOUSE_RESEARCH_NOT_CONSENSUS',
            unit='KRW_PER_SHARE',use='VALUATION_CONTEXT_ONLY',fy1_receipt_sha256='1'*64,
            estdate='2026-11-18',period='2027.12E',value='90'),
            denominators=[dict(kind='FY1_EPS',origin='REPORTED_ESTIMATE',
              observed_on='2026-11-18',unit='CURRENCY_PER_CURRENT_TRADED_SHARE',
              value=100,period='2026.12E',ref_id='business-denominator:1')])
        self.assertEqual(build_basis_review([],visible)['following_eps_context']
                         ['same_house_same_vintage_change_pct'],-10)
        for change in (dict(period='2028.12E'),dict(unit='USD_PER_SHARE'),
                       dict(estdate='2026-11-19'),dict(source_kind='Finnhub')):
            v=copy.deepcopy(visible); v['following_eps'].update(change)
            self.assertIsNone(build_basis_review([],v))
        v=copy.deepcopy(visible);v['denominators']=[dict(kind='FORWARD_PE',value=12)]
        self.assertIsNone(build_basis_review([],v))

    def test_bound_and_order(self):
        rows=[compare('revenue',100,80),compare('operating_income',20,8)]
        for idx in range(25):
            rows.append(entry('assets',100,role='point_in_time',start='2026-09-30',
                              doc='d'+str(idx),identity='a'*150+str(idx)))
            rows.append(entry('liabilities',60,role='point_in_time',start='2026-09-30',
                              doc='d'+str(idx),identity='b'*150+str(idx)))
        a=build_basis_review(rows,{})
        self.assertEqual(a,build_basis_review(list(reversed(rows)),{}))
        self.assertLessEqual(_bytes(a),MAX_BYTES)


if __name__ == '__main__':
    unittest.main()
