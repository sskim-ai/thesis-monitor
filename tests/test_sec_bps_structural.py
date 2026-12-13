from copy import deepcopy

import pytest

from app.services.filing_per_share import official_methods
from app.services.unified_run_artifacts import sha256_bytes
from tests.test_official_filing_per_share import inputs


def context(key, *, instant='2025-12-31', issuer=42, dimensions='', extra=''):
    return (f'<xbrli:context id="{key}"><xbrli:entity>'
            f'<xbrli:identifier scheme="https://www.sec.gov/CIK">{issuer}</xbrli:identifier>'
            f'{dimensions}</xbrli:entity><xbrli:period><xbrli:instant>{instant}</xbrli:instant>'
            f'</xbrli:period>{extra}</xbrli:context>')


def column(axis, member):
    return (f'<xbrli:segment><dim:explicitMember dimension="{axis}">{member}'
            '</dim:explicitMember></xbrli:segment>')


def preferred(text='0', attrs='', ctx='balance', cell='pref'):
    return (f'<ix:nonFraction name="g:PreferredStockSharesOutstanding" unitRef="shares"'
            f' contextRef="{ctx}" id="{cell}" {attrs}>{text}</ix:nonFraction>')


def calculate(tmp_path, claims, *, contexts='', book_context='balance', share_context='balance',
              listing_axis='', replace_contexts=None):
    fin, scope = inputs(tmp_path, 2)
    p = tmp_path / 'annual'
    wire = p.read_bytes().replace(b' xmlns:g=', b' xmlns:dim="http://xbrl.org/2006/xbrldi" '
        b'xmlns:tr="http://www.xbrl.org/inlineXBRL/transformation/2022-02-16" '
        b'xmlns:sec="http://www.sec.gov/inlineXBRL/transformation/2015-08-31" '
        b'xmlns:g2="http://fasb.org/us-gaap/2025" xmlns:other="https://example.test/axes" '
        b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:g=')
    if listing_axis:
        wire = wire.replace(b'>Common Stock<', b'>Class A Common Stock<')
        wire = wire.replace(b'</xbrli:entity>', listing_axis.encode() + b'</xbrli:entity>', 1)
    body = context('balance') if replace_contexts is None else replace_contexts
    body += contexts + f'''
        <xbrli:unit id="usd"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
        <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
        <ix:nonFraction name="g:StockholdersEquity" unitRef="usd"
          contextRef="{book_context}" decimals="INF" id="equity">750</ix:nonFraction>
        <ix:nonFraction name="g:CommonStockSharesOutstanding" unitRef="shares"
          contextRef="{share_context}" decimals="INF" id="shares-cell">75</ix:nonFraction>''' + claims
    wire = wire.replace(b'</html>', body.encode() + b'</html>')
    p.write_bytes(wire)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(wire)
    for concept, metric, unit, value in (
        ('StockholdersEquity', 'common_equity', 'USD', 750),
        ('CommonStockSharesOutstanding', 'common_shares_outstanding', 'shares', 75),
    ):
        row = deepcopy(scope['candidate_occurrences'][0])
        row.update(metric=metric, semantic='us-gaap:' + concept, unit=unit)
        row['source_occurrence'].update(start=None, val=value)
        scope['candidate_occurrences'].append(row)
    return official_methods(fin, scope, {'security_type': 'common_stock'},
                            dict(currency='USD', price_basis='close'))['PBR']


@pytest.mark.parametrize('variant,qualified', [
    ('exact', True), ('integer_precision', True), ('rounded', False),
    ('unknown_competitor', False), ('class_positive', False), ('nil_competitor', False),
    ('wrong_unit_competitor', False), ('complex_competitor', False), ('duplicate_zero', True),
    ('irrelevant', True), ('fixed_zero', True), ('fixed_conflict', False),
    ('word_zero', True), ('word_conflict', False),
])
def test_preferred_absence_is_exact_for_all_encodings(tmp_path, variant, qualified):
    exact = preferred(attrs='decimals="INF"')
    fixed = preferred('none', 'format="tr:fixed-zero" scale="3" decimals="-3"')
    word = preferred('no', 'format="sec:numwordsen" decimals="INF"')
    conflicting = preferred('one', 'format="sec:numwordsen" decimals="INF"', cell='unknown')
    class_axis = column('g:StatementClassOfStockAxis', 'g:PreferredStockSeriesAMember')
    other = context('class', dimensions=class_axis)
    other += context('complex', extra='<xbrli:scenario><unparsed/></xbrli:scenario>')
    other += context('previous', instant='2025-09-30') + context('unrelated', issuer=41)
    cases = {
        'exact': exact, 'integer_precision': preferred(attrs='decimals="0"'),
        'rounded': preferred(attrs='decimals="-6"'),
        'unknown_competitor': exact + conflicting,
        'class_positive': exact + preferred('1', 'decimals="0"', 'class', 'class-one'),
        'nil_competitor': exact + preferred('', 'xsi:nil="true"', cell='nil'),
        'wrong_unit_competitor': exact + preferred('1', 'decimals="0"', cell='unit').replace('="shares"', '="usd"'),
        'complex_competitor': exact + preferred('1', 'decimals="0"', 'complex', 'complex-one'),
        'duplicate_zero': exact + preferred('0', 'decimals="0"', cell='other-zero'),
        'irrelevant': exact + preferred('1', 'decimals="0"', 'previous', 'prior-one')
            + preferred('1', 'decimals="0"', 'unrelated', 'other-one'),
        'fixed_zero': fixed, 'fixed_conflict': fixed + conflicting,
        'word_zero': word, 'word_conflict': word + conflicting,
    }
    result = calculate(tmp_path, cases[variant], contexts=other)
    assert result['qualified'] == qualified
    assert result['value'] == (10 if qualified else None)
    if not qualified:
        assert 'COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED' in result['reasons']


@pytest.mark.parametrize('kind,qualified', [
    ('same-semantics', True), ('aliases', True), ('word-alias', True),
    ('wrong-instant', False), ('wrong-issuer', False), ('different-class', False),
    ('different-namespace', False), ('typed', False), ('scenario', False),
    ('duplicate-id', False), ('quote-unit', False), ('unresolved-prefix', False),
])
def test_bps_context_identity_uses_meaning_not_xml_id(tmp_path, kind, qualified):
    claim = preferred(attrs='decimals="INF"')
    listing = eq_dims = share_dims = ''
    if kind in ('aliases', 'different-class', 'different-namespace', 'unresolved-prefix'):
        listing = eq_dims = column('g:StatementClassOfStockAxis', 'g:ClassACommonStockMember')
        prefix = {'different-namespace': 'other', 'unresolved-prefix': 'unbound'}.get(kind, 'g2')
        member = 'ClassBCommonStockMember' if kind == 'different-class' else 'ClassACommonStockMember'
        share_dims = column(prefix + ':StatementClassOfStockAxis', prefix + ':' + member)
    extra = {
        'typed': '<xbrli:segment><dim:typedMember dimension="g:Test"><value/></dim:typedMember></xbrli:segment>',
        'scenario': '<xbrli:scenario><value/></xbrli:scenario>',
    }.get(kind, '')
    shares = context('s', dimensions=share_dims, extra=extra,
                     issuer=41 if kind == 'wrong-issuer' else 42,
                     instant='2025-09-30' if kind == 'wrong-instant' else '2025-12-31')
    if kind == 'duplicate-id':
        shares += context('s', issuer=41)
    if kind == 'quote-unit':
        shares += '<xbrli:unit id="shares"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>'
    eq = context('e', dimensions=eq_dims)
    if kind == 'word-alias':
        claim = preferred('none', 'format="sec:numwordsen" decimals="INF"', ctx='e')
    result = calculate(tmp_path, claim, contexts=eq + shares,
                       book_context='e', share_context='s', listing_axis=listing)
    assert result['qualified'] == qualified
    assert result['value'] == (10 if qualified else None)
    if qualified:
        assert {r['context_id'] for r in result['observations']} == {'e', 's'}
        assert all('_book_context' not in r for r in result['observations'])


def test_context_dimension_order_has_no_identity_effect():
    from app.services.filing_per_share import _context_dims

    axes = [('g:ClassAxis', 'g:A'), ('g:RightsAxis', 'g:B')]
    aliases = [('h:RightsAxis', 'h:B'), ('h:ClassAxis', 'h:A')]
    name = lambda q: ('urn:test', q.split(':')[1])
    assert _context_dims(axes, name) == _context_dims(aliases, name)
    assert _context_dims(axes + [axes[0]], name) is None
