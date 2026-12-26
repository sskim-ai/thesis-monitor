"""No-network contract tests; actual SEC bytes are exercised by archive replay."""
import unittest
from html import escape

from app.services.official_security_identity_service import parse_sec_cover_page_identity

CIK = '0000123456'
GAAP = 'us-gaap:StatementClassOfStockAxis'
EXCH = 'dei:EntityListingsExchangeAxis'


def ctx(key, axes=(), cik=CIK):
    segment = ('<xbrli:segment>' + ''.join(
        f'<xbrldi:explicitMember dimension="{axis}">{member}</xbrldi:explicitMember>'
        for axis, member in axes) + '</xbrli:segment>') if axes else ''
    return (f'<xbrli:context id="{key}"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">'
            f'{cik}</xbrli:identifier>{segment}</xbrli:entity><xbrli:period>'
            '<xbrli:startDate>2026-01-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate>'
            '</xbrli:period></xbrli:context>')


def fact(key, name, value):
    return f'<ix:nonNumeric contextRef="{key}" name="dei:{name}">{escape(value)}</ix:nonNumeric>'


def row(key, symbol='TEST', title='Capital stock, par value $.20 per share', exchange='New York Stock Exchange'):
    return ''.join(fact(key,k,v) for k,v in (
        ('TradingSymbol',symbol),('Security12bTitle',title),('SecurityExchangeName',exchange)))


def cover(contexts, rows, *, domicile='New York', form='10-Q', cik=CIK):
    return ('''<html xmlns="http://www.w3.org/1999/xhtml"
        xmlns:xbrli="http://www.xbrl.org/2003/instance"
        xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
        xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
        xmlns:dei="http://xbrl.sec.gov/dei/2026"
        xmlns:exch="http://xbrl.sec.gov/exch/2026"
        xmlns:us-gaap="http://fasb.org/us-gaap/2026"
        xmlns:fake="http://invalid.example/namespace">
        <body>''' + ctx('issuer',cik=cik) + ''.join(contexts)
        + fact('issuer','EntityCentralIndexKey',cik)
        + fact('issuer','EntityRegistrantName','Example Inc.')
        + fact('issuer','DocumentType',form)
        + fact('issuer','EntityIncorporationStateCountryCode',domicile)
        + ''.join(rows) + '</body></html>')


def axes(exchange='exch:XNYS', stock='us-gaap:CommonStockMember'):
    return [(EXCH,exchange),(GAAP,stock)]


def parse(html, *, exchange='NYSE', ticker='TEST', cik=CIK, form='10-Q'):
    kwargs=dict(ticker=ticker,cik=cik,source_form=form,source_url='https://www.sec.gov/example',
                filing_accession='0000123456-26-000001',filing_date='2026-10-21')
    if exchange is not None:
        kwargs['expected_exchange']=exchange
    return parse_sec_cover_page_identity(html,**kwargs)


class SecCompoundIdentityTests(unittest.TestCase):
    def test_exact_exchange_filters_other_listing_and_debt(self):
        h=cover([ctx('target',axes()),ctx('other',axes('exch:XCHI')),
                 ctx('debt',axes(stock='fake:NotesMember'))],
                [row('target'),row('other',exchange='NYSETX'),row('debt',symbol='TEST 27',title='Notes due 2027')])
        result=parse(h)
        self.assertEqual((result.ticker,result.exchange,result.security_type,result.issuer_type),
                         ('TEST','NYSE','common_stock','domestic_us'))
        with self.assertRaisesRegex(ValueError,'official_cover_security_not_unique'):
            parse(h,exchange=None)

    def test_dimension_order_independent(self):
        self.assertEqual(parse(cover([ctx('s',list(reversed(axes())))],[row('s')])).exchange,'NYSE')

    def test_nasdaq_explicit_member(self):
        self.assertEqual(parse(cover([ctx('s',axes('exch:XNAS'))],
                         [row('s',exchange='Nasdaq Global Select Market')]),exchange='NASDAQ').exchange,'NASDAQ')

    def test_wrong_requested_exchange(self):
        with self.assertRaises(ValueError):
            parse(cover([ctx('s',axes())],[row('s')]),exchange='NASDAQ')

    def test_wrong_exchange_label_even_if_legacy_alias(self):
        for label in ('NYSETX','New York Stock Exchange Texas','NASDAQ'):
            with self.subTest(label=label),self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                parse(cover([ctx('s',axes())],[row('s',exchange=label)]))

    def test_duplicate_inconsistent_label_not_erased(self):
        for rows in ([row('s'),fact('s','SecurityExchangeName','NYSETX')],
                     [fact('s','SecurityExchangeName','NYSETX'),row('s')]):
            with self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                parse(cover([ctx('s',axes())],rows))

    def test_contradictory_symbol_not_erased(self):
        with self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
            parse(cover([ctx('s',axes()),ctx('valid',axes())],
                        [row('s'),fact('s','TradingSymbol','OTHER'),row('valid')]))

    def test_unqualified_axes_and_namespace(self):
        for dims in ([(EXCH,'fake:XNYS'),(GAAP,'us-gaap:CommonStockMember')],
                     [('fake:EntityListingsExchangeAxis','exch:XNYS'),(GAAP,'us-gaap:CommonStockMember')],
                     axes()+[('fake:UnrelatedAxis','fake:Value')],
                     [(EXCH,'exch:XNYS'),(EXCH,'exch:XNYS')],
                     axes('exch:UNKNOWN')):
            with self.subTest(dims=dims),self.assertRaises(ValueError):
                parse(cover([ctx('s',dims)],[row('s')]))

    def test_wrong_issuer_form_and_symbol(self):
        h=cover([ctx('s',axes())],[row('s')])
        for kw in (dict(cik='0000654321'),dict(form='10-K'),dict(ticker='OTHER')):
            with self.subTest(kw=kw),self.assertRaises(ValueError):
                parse(h,**kw)

    def test_target_context_wrong_cik(self):
        with self.assertRaises(ValueError):
            parse(cover([ctx('s',axes(),cik='0000654321')],[row('s')]))

    def test_same_symbol_distinct_stock_classes_rejected(self):
        h=cover([ctx('a',axes(stock='us-gaap:CommonClassAMember')),
                 ctx('b',axes(stock='us-gaap:CommonClassBMember'))],
                [row('a',title='Class A Common stock'),row('b',title='Class B Common stock')])
        with self.assertRaisesRegex(ValueError,'official_cover_security_not_unique'):
            parse(h)

    def test_class_member_matches_title(self):
        h=cover([ctx('a',axes(stock='us-gaap:CommonClassAMember'))],[row('a',title='Class A Common stock')])
        self.assertEqual(parse(h).share_class,'Class A')
        for title in ('Class B Common stock','Common stock'):
            with self.assertRaisesRegex(ValueError,'official_cover_compound_stock_class_unqualified'):
                parse(cover([ctx('a',axes(stock='us-gaap:CommonClassAMember'))],[row('a',title=title)]))

    def test_compound_not_authority_for_debt_preferred_ads_or_underlying(self):
        for title in ('Notes due 2027','Preferred stock','American Depositary Shares',
                      'Certificates representing Common stock','Ordinary shares'):
            with self.subTest(title=title),self.assertRaises(ValueError):
                parse(cover([ctx('s',axes())],[row('s',title=title)]))
        with self.assertRaisesRegex(ValueError,'official_cover_compound_stock_class_unqualified'):
            parse(cover([ctx('s',axes(stock='fake:UnverifiedMember'))],[row('s')]))

    def test_legacy_single_axis_common_and_ads(self):
        for title,kind in (('Common stock','common_stock'),('American Depositary Shares','ads')):
            html=cover([ctx('s',[(GAAP,'us-gaap:CommonStockMember')])],[row('s',title=title)])
            self.assertEqual(parse(html,exchange=None),parse(html))
            self.assertEqual(parse(html).security_type,kind)

    def test_duplicate_context_id_rejected(self):
        with self.assertRaisesRegex(ValueError,'official_cover_context_id_not_unique'):
            parse(cover([ctx('s',axes()),ctx('s',axes())],[row('s')]))

    def test_second_same_class_duplicate_identical_listing(self):
        h=cover([ctx('a',axes()),ctx('b',axes())],[row('a'),row('b')])
        self.assertEqual(parse(h).ticker,'TEST')

    def test_strict_exchange_applies_to_single_and_issuer_contexts(self):
        for dims in ([(GAAP,'us-gaap:CommonStockMember')], []):
            for label in ('NYSETX', 'New York Stock Exchange Texas', 'NASDAQ'):
                h = cover([ctx('s',dims)],[row('s',exchange=label)])
                with self.subTest(dims=dims,label=label), self.assertRaisesRegex(
                        ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                    parse(h)
            self.assertEqual(parse(cover([ctx('s',dims)],[row('s')])).exchange,'NYSE')

    def test_legacy_unscoped_exchange_alias_preserved(self):
        for dims in ([(GAAP,'us-gaap:CommonStockMember')], []):
            h=cover([ctx('s',dims)],[row('s',exchange='NYSETX')])
            self.assertEqual(parse(h,exchange=None).exchange,'NYSE')

    def test_single_and_issuer_context_conflicts_not_erased(self):
        for dims in ([(GAAP,'us-gaap:CommonStockMember')], []):
            for rows in ([row('s'),fact('s','SecurityExchangeName','NYSETX')],
                         [fact('s','SecurityExchangeName','NYSETX'),row('s')],
                         [row('s'),fact('s','TradingSymbol','OTHER'),row('valid')]):
                h=cover([ctx('s',dims),ctx('valid',dims)],rows)
                with self.subTest(dims=dims,rows=rows), self.assertRaisesRegex(
                        ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                    parse(h)

    def test_filtered_other_listing_is_not_single_axis_authority(self):
        h=cover([ctx('s',[(GAAP,'us-gaap:CommonStockMember')]),ctx('other',axes('exch:XCHI'))],
                [row('s',exchange='NYSETX'),row('other',exchange='NYSETX')])
        with self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
            parse(h)

    def test_nasdaq_already_reported_display_names_preserved(self):
        for dims in ([(GAAP,'us-gaap:CommonStockMember')],[],axes('exch:XNAS')):
            for label in ('The Nasdaq Global Select Market','The Nasdaq Stock Market LLC',
                          'NASDAQ Global Select Market','Nasdaq Stock Market LLC'):
                h=cover([ctx('s',dims)],[row('s',exchange=label)])
                self.assertEqual(parse(h,exchange='NASDAQ').exchange,'NASDAQ')

    def test_scoped_fallback_exchange_conflict(self):
        issuer=''.join(fact('issuer',k,v) for k,v in (
            ('EntityCentralIndexKey',CIK),('EntityRegistrantName','Example Inc.'),
            ('EntityIncorporationStateCountryCode','New York'),('DocumentType','10-Q')))
        self.assertEqual(parse(issuer+row('s')).exchange,'NYSE')
        with self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
            parse(issuer+row('s',exchange='NYSETX')+row('s'))
        # A legacy title-only fallback may join only matching explicit labels.
        split=issuer+fact('symbol','TradingSymbol','TEST')+fact('symbol','SecurityExchangeName','NYSE')
        title=fact('title','Security12bTitle','Common stock')
        self.assertEqual(parse(split+title+fact('title','SecurityExchangeName','New York Stock Exchange')).exchange,'NYSE')
        with self.assertRaises(ValueError):
            parse(split+title+fact('title','SecurityExchangeName','NYSETX'))
        with self.assertRaises(ValueError):
            parse(split+title+fact('title','SecurityExchangeName','NYSETX')
                  +fact('title','SecurityExchangeName','NYSE'))

    def test_exact_nyse_display_name_with_article_across_context_shapes(self):
        # SEC covers may use the complete exchange name including the
        # definite article. This is a label, not a second venue or alias
        # inferred from a substring. Keep preferred/debt separate.
        for dims in ([(GAAP,'us-gaap:CommonStockMember')], [], axes()):
            h = cover([ctx('common',dims),
                       ctx('preferred',[(GAAP,'fake:PreferredMember')])],
                      [row('common',title='Common stock',
                           exchange='The New York Stock Exchange'),
                       row('preferred',symbol='TEST PR D',
                           title='Depositary Shares representing Preferred Stock',
                           exchange='The New York Stock Exchange')])
            with self.subTest(dims=dims):
                result=parse(h)
                self.assertEqual((result.ticker,result.exchange,result.security_type,result.issuer_type),
                                 ('TEST','NYSE','common_stock','domestic_us'))
                with self.assertRaises(ValueError):
                    parse(h,ticker='TEST PR D')

    def test_nyse_article_with_nonmatching_venue_is_still_refused(self):
        for dims in ([(GAAP,'us-gaap:CommonStockMember')], [], axes()):
            for label in ('The New York Stock Exchange Texas',
                          'The New York Stock Exchange Arca',
                          'NYSE Arca, Inc.', 'NYSETX'):
                h = cover([ctx('s',dims)],[row('s',exchange=label)])
                with self.subTest(dims=dims,label=label),self.assertRaisesRegex(
                        ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                    parse(h)
            h = cover([ctx('s',dims)], [row('s',exchange='The New York Stock Exchange'),
                                      fact('s','SecurityExchangeName','NASDAQ')])
            with self.assertRaisesRegex(ValueError,'official_cover_listing_exchange_or_fact_conflict'):
                parse(h)

    def test_exact_nyse_name_in_legacy_complete_row_and_split_title(self):
        issuer=''.join(fact('issuer',k,v) for k,v in (
            ('EntityCentralIndexKey',CIK),('EntityRegistrantName','Example Inc.'),
            ('EntityIncorporationStateCountryCode','New York'),('DocumentType','10-Q')))
        self.assertEqual(parse(issuer+row('s',exchange='The New York Stock Exchange')).exchange,'NYSE')
        split=issuer+fact('symbol','TradingSymbol','TEST')+fact(
            'symbol','SecurityExchangeName','The New York Stock Exchange')
        title=fact('title','Security12bTitle','Common stock')
        self.assertEqual(parse(split+title+fact(
            'title','SecurityExchangeName','The New York Stock Exchange')).exchange,'NYSE')
        with self.assertRaises(ValueError):
            parse(split+title+fact('title','SecurityExchangeName','NYSE Arca, Inc.'))

    def test_namespace_host_matches_literal_dots(self):
        h=cover([ctx('s',axes())],[row('s')])
        for domain,lookalike in (('xbrl.sec.gov/exch','xbrlXsecYgov/exch'),
                                 ('xbrl.sec.gov/dei','xbrlXsecYgov/dei'),
                                 ('fasb.org/','fasbXorg/')):
            with self.subTest(domain=domain),self.assertRaises(ValueError):
                parse(h.replace(domain,lookalike))

    def test_other_legacy_exact_venue_is_not_expanded(self):
        h=cover([ctx('s',[(GAAP,'us-gaap:CommonStockMember')])],[row('s',exchange='AMEX')])
        self.assertEqual(parse(h,exchange='AMEX').exchange,'AMEX')
        with self.assertRaises(ValueError):
            parse(h)


if __name__ == '__main__':
    unittest.main()
