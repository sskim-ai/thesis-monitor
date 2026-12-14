from collections import defaultdict

import pytest

from app.services.filing_per_share import _document, _preferred_absence


ISSUER = '0000000042'
DAY = '2026-09-30'


def _context(name, issuer=ISSUER, instant=DAY):
    return (f'<x:context id="{name}"><x:entity><x:identifier scheme="http://www.sec.gov/CIK">{issuer}'
            f'</x:identifier></x:entity><x:period><x:instant>{instant}</x:instant></x:period></x:context>')


def _facts(route, *, value='400', unit='dollars', claim_context='target', nil=False):
    template = ('<html xmlns:x="http://www.xbrl.org/2003/instance" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                'xmlns:iso="http://www.xbrl.org/2003/iso4217" xmlns:gaap="http://fasb.org/us-gaap/2026" '
                'xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">')
    nillable = ' xsi:nil="true"' if nil else ''
    raw = (template + _context('target') + _context('previous',instant='2026-06-30')
           + _context('other',issuer='0000000043')
           + '<x:unit id="shares"><x:measure>x:shares</x:measure></x:unit>'
           + '<x:unit id="dollars"><x:measure>iso:USD</x:measure></x:unit>'
           + (f'<ix:nonFraction name="gaap:PreferredStockShares{route}" id="share-0" '
              'contextRef="target" unitRef="shares" decimals="INF">0</ix:nonFraction>')
           + (f'<ix:nonFraction name="gaap:PreferredStockLiquidationPreference" id="claim" '
              f'contextRef="{claim_context}" unitRef="{unit}" decimals="INF"{nillable}>{value}</ix:nonFraction>')
           + '</html>')
    by_instant = defaultdict(list)
    _document(raw.encode(), ISSUER, preferred_facts=by_instant)
    return by_instant[DAY]


@pytest.mark.parametrize('route',['Outstanding','Issued'])
@pytest.mark.parametrize('claim,expected',[
    ({},False),
    ({'value':'0'},True),
    ({'value':'0','unit':'shares'},False),
    ({'value':'unreadable'},False),
    ({'claim_context':'previous'},True),
    ({'claim_context':'other'},True),
])
def test_relevant_monetary_claim_is_checked_before_either_share_zero(route,claim,expected):
    result = _preferred_absence(_facts(route, **claim), 'target')
    assert result[0] is expected
    if expected:
        assert result[1:] == (['share-0'], 'PreferredStockShares'+route)


def test_nil_money_placeholder_is_not_a_claim_or_authority_for_an_inferred_zero():
    assert _preferred_absence(_facts('Outstanding',nil=True,value=''), 'target')[0]
    assert not _preferred_absence(_facts('Issued',nil=True,value=''), 'target')[0]
    assert not _preferred_absence(_facts('Outstanding',nil=True,value='positive'), 'target')[0]
