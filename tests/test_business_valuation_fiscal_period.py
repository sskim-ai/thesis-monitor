"""No provider/model calls. Same-filing owner pairs are the only extension."""
import copy
import unittest

from app.services.business_valuation_basis import build_basis_review, MAX_BYTES, _bytes

CUR=('2026-09-04','2026-12-03')
PRIOR=('2025-08-29','2025-11-27')
SEC='sec_companyfacts_entity_wide'


def absolute(metric, value, *, period=CUR, position='current', doc='sec-filing',
             currency='USD', basis=SEC, role='reported_quarter_duration', suffix=''):
    ident=':'.join((metric,position,*period,doc,currency,basis,role,suffix))
    obs=dict(metric=metric,value=value,period_role=role,current_prior_role=position,
             period_start=period[0],period_end=period[1],source_document_id=doc,
             currency=currency,statement_basis=basis,unit=currency,semantic='reported:'+metric)
    return dict(ref_id='source-business:'+ident,role='BUSINESS_CONTEXT',source_refs=[ident],
                observation=dict(ref_id=ident,kind='REPORTED_ABSOLUTE_CONTEXT_ONLY',observation=obs))


def comp(metric, current, prior, *, period=CUR, previous=PRIOR, doc='sec-filing',
         basis=SEC, currency='USD', role='single_quarter', suffix='', growth=None):
    row=absolute(metric,current,period=period,doc=doc,basis=basis,currency=currency,role=role,suffix=suffix)
    row['observation']['kind']='REPORTED_COMPARISON'
    row['observation']['observation'].update(
        current_value=current,prior_comparable_value=prior,period_type=role,
        source_receipt=doc,prior_period_start=previous[0],prior_period_end=previous[1],
        growth_pct=growth)
    return row


def group(rows, role='quarter'):
    result=build_basis_review(rows,{})
    return next((g for g in (result or {}).get('groups',[]) if g['period_role']==role),{})


def inputs(previous=PRIOR):
    return [comp('revenue',100,80,previous=previous,growth=25.0),
            comp('operating_income',40,20,previous=previous,growth=100.0),
            absolute('gross_profit',50),
            absolute('gross_profit',32,period=previous,position='comparative')]


class FiscalPeriodTests(unittest.TestCase):
    def test_53_week_shift_exact_owner_pair(self):
        rows=inputs()
        original=copy.deepcopy(rows)
        g=group(rows)
        self.assertEqual(g['prior_period'],list(PRIOR))
        self.assertEqual(g['ratios']['operating_income_to_revenue_pct'],[40.,25.])
        self.assertEqual(g['ratios']['gross_profit_to_revenue_pct'],[50.,40.])
        self.assertEqual(g['ratios']['revenue_reported_change_pct'],[25.])
        self.assertEqual(g['ratios']['operating_income_reported_change_pct'],[100.])
        self.assertEqual(g['operand_refs']['gross_profit'],[rows[2]['ref_id'],rows[3]['ref_id']])
        self.assertEqual(rows,original)
        self.assertEqual(build_basis_review(rows,{}),build_basis_review(list(reversed(rows)),{}))

    def test_52_week_shift(self):
        previous=('2025-09-05','2025-12-04')
        self.assertEqual(group(inputs(previous))['prior_period'],list(previous))

    def test_no_pair_no_nearest_date(self):
        rows=[absolute('revenue',100),absolute('operating_income',40),
              absolute('revenue',80,period=PRIOR,position='comparative'),
              absolute('operating_income',20,period=PRIOR,position='comparative')]
        self.assertEqual(group(rows)['ratios']['operating_income_to_revenue_pct'],[40.])

    def test_unequal_duration_not_inferred(self):
        previous=('2025-08-29','2025-12-04')
        g=group(inputs(previous))
        self.assertNotIn('prior_period',g)
        self.assertEqual(g['ratios']['operating_income_to_revenue_pct'],[40.])
        self.assertNotIn('revenue_reported_change_pct',g['ratios'])

    def test_conflicting_explicit_pairs_not_resolved_by_other_metric(self):
        rows=[comp('revenue',100,80,previous=PRIOR,growth=25.),
              comp('operating_income',40,20,previous=('2025-09-05','2025-12-04'),growth=100.)]
        g=group(rows)
        self.assertNotIn('prior_period',g)
        self.assertEqual(g['ratios']['operating_income_to_revenue_pct'],[40.])

    def test_conflicting_operand_disables_comparative_join(self):
        rows=inputs()+[comp('revenue',101,80,suffix='distinct')]
        g=group(rows)
        self.assertNotIn('prior_period',g)
        self.assertNotIn('operating_income_to_revenue_pct',g.get('ratios',{}))

    def test_missing_current_operand_does_not_allow_other_owner_to_rescue_pair(self):
        # The declared SEC comparison still has exact scope/date metadata.
        # Its invalid current value cannot be supplied by the absolute row;
        # nor can another metric's good comparison rescue the period join.
        rows=[comp('revenue',None,80),absolute('revenue',100),
              comp('operating_income',40,20)]
        g=group(rows)
        self.assertNotIn('prior_period',g)
        self.assertEqual(g['ratios']['operating_income_to_revenue_pct'],[40.])
        self.assertEqual(g,group(list(reversed(rows))))

    def test_link_requires_same_source_and_currency(self):
        for kwargs in ({'doc':'other'},{'currency':'TWD'},{'basis':'consolidated'},
                       {'role':'year_to_date_cumulative'}):
            with self.subTest(kwargs=kwargs):
                rows=inputs()[:3]+[absolute('gross_profit',32,period=PRIOR,position='comparative',**kwargs)]
                self.assertEqual(group(rows)['ratios']['gross_profit_to_revenue_pct'],[50.])

    def test_growth_not_manufactured(self):
        rows=[comp('revenue',100,80,growth=None),comp('operating_income',40,20,growth=99.0)]
        g=group(rows)
        self.assertEqual(g['ratios']['operating_income_to_revenue_pct'],[40.,25.])
        self.assertNotIn('revenue_reported_change_pct',g['ratios'])
        self.assertNotIn('operating_income_reported_change_pct',g['ratios'])

    def test_kr_noncalendar_behavior_unchanged(self):
        rows=[comp('revenue',100,80,basis='consolidated',currency='KRW',growth=25.),
              comp('operating_income',40,20,basis='consolidated',currency='KRW',growth=100.)]
        self.assertEqual(group(rows)['ratios']['operating_income_to_revenue_pct'],[40.])

    def test_calendar_sec_prior_preserved(self):
        period=('2026-07-01','2026-09-30'); previous=('2025-07-01','2025-09-30')
        rows=[comp('revenue',100,80,period=period,previous=previous,growth=25.),
              comp('operating_income',40,20,period=period,previous=previous,growth=100.)]
        self.assertEqual(group(rows)['ratios']['operating_income_to_revenue_pct'],[40.,25.])

    def test_budget_does_not_displace_current_instant_group(self):
        rows=inputs()
        # Long prior-only ref means enhancement won't fit; current rows and
        # balance-sheet rows still do (no evidence dropped from full input).
        rows[3]=absolute('gross_profit',32,period=PRIOR,position='comparative',suffix='p'*3000)
        instant=('2026-12-03','2026-12-03')
        rows += [absolute('assets',100,period=instant,role='point_in_time'),
                 absolute('liabilities',70,period=instant,role='point_in_time')]
        result=build_basis_review(rows,{})
        self.assertLessEqual(_bytes(result),MAX_BYTES)
        self.assertEqual([g['period_role'] for g in result['groups']],['quarter','instant'])
        self.assertEqual(result['groups'][0]['ratios']['gross_profit_to_revenue_pct'],[50.])
        self.assertEqual(result['groups'][1]['ratios']['liabilities_to_assets_pct'],[70.])

    def test_instant_and_ytd_cannot_join_quarter(self):
        rows=inputs()[:2]+[
            absolute('gross_profit',50,role='year_to_date_cumulative'),
            absolute('gross_profit',32,period=PRIOR,position='comparative',role='year_to_date_cumulative')]
        self.assertNotIn('gross_profit_to_revenue_pct',group(rows)['ratios'])


if __name__ == '__main__':
    unittest.main()
