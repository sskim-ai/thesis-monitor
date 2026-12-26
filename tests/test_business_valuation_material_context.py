"""Price-blind balance/expense supplement never replaces original P2 groups."""
import copy
import unittest

from app.services.business_valuation_basis import MAX_BYTES, _bytes, build_basis_review

SEC = 'sec_companyfacts_entity_wide'
CURRENT = '2026-11-22'
EARLIER = '2026-08-30'


def point(metric, val, end=CURRENT, *, prior_of=None, doc='filing-1', basis=SEC, currency='USD', suffix=''):
    ident = ':'.join((metric, end, doc, basis, currency, suffix))
    obs = dict(metric=metric, value=val, period_start=end, period_end=end, period_role='point_in_time',
               period_kind='instant', current_prior_role='comparative' if prior_of else 'current',
               currency=currency, unit=currency, semantic='us-gaap:'+metric, statement_basis=basis,
               source_document_id=doc)
    if prior_of:
        obs['reported_balance_comparison'] = dict(scope='SAME_FILING_EARLIER_BALANCE_CONTEXT_ONLY',
            valuation_denominator_eligible=False, direction_eligible=False, current_ref=prior_of['source_refs'][0],
            comparison=dict(current_as_of=CURRENT, earlier_as_of=end))
    return dict(ref_id='source-business:'+ident, role='BUSINESS_CONTEXT', source_refs=[ident],
                observation=dict(ref_id=ident, kind='REPORTED_ABSOLUTE_CONTEXT_ONLY', observation=obs))


def rows():
    return [point('assets', 95167), point('liabilities', 71301),
            point('cash_and_cash_equivalents', 22333), point('dividends_payable_current', 13314),
            point('long_term_debt_current',2249),point('long_term_debt_noncurrent',3912),
            point('current_assets',51646),point('current_liabilities',62138)]


def group(source):
    return build_basis_review(source,{})['groups'][0]


class MaterialValuationContextTests(unittest.TestCase):
    def test_unrelated_event_text_does_not_break_optional_review(self):
        rr=rows()
        event=dict(ref_id='source-business:event',role='BUSINESS_CONTEXT',source_refs=['event'],
                   observation=dict(ref_id='event',kind='REPORTED_EVENT_CONTEXT_ONLY',
                                    observation='Issuer announced filing.'))
        self.assertEqual(build_basis_review(rr,{}),build_basis_review(rr+[event],{}))

    def test_exact_balance_ratios_without_debt_aggregation(self):
        rr=rows()
        orig=copy.deepcopy(rr)
        g=group(rr)
        self.assertEqual(g['ratios']['dividends_payable_to_total_liabilities_pct'],[18.67])
        self.assertEqual(g['ratios']['current_long_term_debt_to_assets_pct'],[2.36])
        self.assertEqual(g['ratios']['noncurrent_long_term_debt_to_assets_pct'],[4.11])
        self.assertEqual(g['ratios']['liabilities_to_assets_pct'],[74.92])
        self.assertNotIn('debt_to_assets_pct',g['ratios'])
        self.assertEqual(rr,orig)
        self.assertEqual(build_basis_review(rr,{}),build_basis_review(rr[::-1],{}))

    def test_prior_only_if_both_operands_exact_same_filing(self):
        rr=rows()
        p1=point('liabilities',53242,EARLIER,prior_of=rr[1])
        p2=point('dividends_payable_current',0,EARLIER,prior_of=rr[3])
        self.assertEqual(group(rr+[p2])['ratios']['dividends_payable_to_total_liabilities_pct'],[18.67])
        g=group(rr+[p1,p2])
        self.assertEqual(g['ratios']['dividends_payable_to_total_liabilities_pct'],[18.67,0.0])
        self.assertEqual(g['prior_period'],[EARLIER,EARLIER])
        self.assertEqual(g['operand_refs']['dividends_payable_current'],[rr[3]['ref_id'],p2['ref_id']])

    def test_wrong_document_or_currency_or_prior_end_not_an_inferred_pair(self):
        rr=rows()
        p=point('liabilities',53242,EARLIER,prior_of=rr[1])
        for kwargs in ({'doc':'other'},{'currency':'KRW'},{'basis':'consolidated'},{'end':'2026-08-29'}):
            opt={'end':EARLIER,'prior_of':rr[3],**kwargs}
            q=point('dividends_payable_current',0,**opt)
            self.assertEqual(group(rr+[p,q])['ratios']['dividends_payable_to_total_liabilities_pct'],[18.67])

    def test_forged_authority_or_ref_cannot_link(self):
        rr=rows()
        p1=point('liabilities',53242,EARLIER,prior_of=rr[1])
        p2=point('dividends_payable_current',0,EARLIER,prior_of=rr[3])
        for key,value in [('direction_eligible',True),('valuation_denominator_eligible',True),('current_ref','missing')]:
            q=copy.deepcopy(p2);q['observation']['observation']['reported_balance_comparison'][key]=value
            self.assertEqual(group(rr+[p1,q])['ratios']['dividends_payable_to_total_liabilities_pct'],[18.67])

    def test_conflicting_current_and_negative_are_not_used(self):
        rr=rows()
        bad=point('dividends_payable_current',1,suffix='duplicate')
        self.assertNotIn('dividends_payable_to_total_liabilities_pct',group(rr+[bad])['ratios'])
        rr[3]['observation']['observation']['value']=-1
        self.assertNotIn('dividends_payable_to_total_liabilities_pct',group(rr)['ratios'])

    def test_budget_does_not_evict_base_groups(self):
        rr=rows()
        b=build_basis_review(rr[:3],{})
        rr[3]['ref_id'] += 'x'*4000
        out=build_basis_review(rr,{})
        self.assertLessEqual(_bytes(out),MAX_BYTES)
        for k,v in b['groups'][0]['ratios'].items():
            self.assertEqual(out['groups'][0]['ratios'][k],v)
        self.assertNotIn('dividends_payable_to_total_liabilities_pct',out['groups'][0]['ratios'])


if __name__ == '__main__':
    unittest.main()
