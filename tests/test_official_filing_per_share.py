from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.filing_per_share import (
    _eps_check, _quote_basis, _ttm, official_methods, period_role, sec_methods,
)
from app.services.bounded_financial_acquisition import sec_base
from app.services.security_identity_service import FOREIGN_US_REPORTING
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


def inputs(tmp_path, value=0):
    filing=dict(form='10-K', role='current', accessionNumber='0000000042-26-000001',
                reportDate='2025-12-31', filingDate='2026-02-01',primaryDocument='annual.htm')
    plan=dict(ticker='EXAMPLE', issuer='42', provider='sec_edgar', cutoff='2026-02-09T00:00:00Z')
    unit='''<xbrli:unit id="per"><xbrli:divide><xbrli:unitNumerator><xbrli:measure>iso:USD</xbrli:measure>
        </xbrli:unitNumerator><xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure>
        </xbrli:unitDenominator></xbrli:divide></xbrli:unit>'''
    wire=f'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
        xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:iso="http://www.xbrl.org/2003/iso4217"
        xmlns:dei="http://xbrl.sec.gov/dei/2025" xmlns:g="http://fasb.org/us-gaap/2025">
        <xbrli:context id="c"><xbrli:entity><xbrli:identifier scheme="https://www.sec.gov/CIK">42</xbrli:identifier>
        </xbrli:entity><xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate>
        <xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>{unit}
        <ix:nonNumeric name="dei:Security12bTitle" contextRef="c">Common Stock</ix:nonNumeric>
        <ix:nonNumeric name="dei:TradingSymbol" contextRef="c">EXAMPLE</ix:nonNumeric>
        <ix:nonFraction name="g:EarningsPerShareDiluted" unitRef="per" contextRef="c" decimals="2"
            sign="{'-' if value<0 else ''}">{abs(value)}</ix:nonFraction></html>'''.encode()
    (tmp_path/'annual').write_bytes(wire)
    row=dict(metric='diluted_eps',semantic='us-gaap:EarningsPerShareDiluted',unit='USD/shares',
             source_row_ordinal=0,raw_sha256='c'*64,
             source_occurrence=dict(accn=filing['accessionNumber'],filed=filing['filingDate'],
                                    start='2025-01-01',end='2025-12-31',val=value))
    fin=dict(plan=plan,directory=tmp_path,receipts=[dict(artifact='annual',raw_sha256=sha256_bytes(wire))],
        acquisition=dict(selected_filings=[filing],documents=[dict(filing=filing,artifact='annual',
            url=sec_base(plan,filing)+'annual.htm')]))
    return fin,dict(candidate_occurrences=[row])


@pytest.mark.parametrize('value', [0, -1.25, 2.5])
def test_filing_value_and_sign_survive_without_quote_and_other_method(tmp_path,value):
    fin,scope=inputs(tmp_path,value)
    result=official_methods(fin,scope,{'security_type':'common_stock'},dict(currency='USD',price_basis='close'))
    eps=result['PER']
    assert eps['value']==value and eps['qualified'] and not eps['quote_basis_comparable']
    assert eps['simple_multiple'] is None
    assert ('NONPOSITIVE_DENOMINATOR_NOT_MEANINGFUL' in eps['reasons']) == (value<=0)
    assert not result['PBR']['qualified']


@pytest.mark.parametrize('field,changed', [('val',9), ('start','2025-02-01'), ('end','2025-11-30')])
def test_companyfacts_must_match_primary_amount_and_both_dates(tmp_path,field,changed):
    fin,scope=inputs(tmp_path,2)
    scope['candidate_occurrences'][0]['source_occurrence'][field]=changed
    assert not sec_methods(fin,scope)['PER']['qualified']


def test_newer_restatement_at_cutoff_requires_its_own_corroborating_primary(tmp_path):
    fin,scope=inputs(tmp_path,2)
    correction=deepcopy(scope['candidate_occurrences'][0])
    correction['source_occurrence'].update(accn='unsigned-other',filed='2026-02-10',val=7)
    scope['candidate_occurrences'].append(correction)
    assert sec_methods(fin,scope)['PER']['value']==2
    correction['source_occurrence']['filed']='2026-02-08'
    assert not sec_methods(fin,scope)['PER']['qualified']
    correction['source_occurrence']['filed']='2026-02-01'
    assert not sec_methods(fin,scope)['PER']['qualified']


def test_class_specific_listing_needs_matching_earnings_class(tmp_path):
    fin,scope=inputs(tmp_path,2)
    path=tmp_path/'annual'
    wire=path.read_bytes().replace(b'>Common Stock<',b'>Class B Common Stock<')
    path.write_bytes(wire)
    fin['receipts'][0]['raw_sha256']=sha256_bytes(wire)
    assert not sec_methods(fin,scope)['PER']['qualified']


@pytest.mark.parametrize("change", [
    None, "wrong_identity", "wrong_amount", "unproved_class", "missing_preferred_proof", "wrong_currency",
])
def test_verified_registered_shares_keep_eps_bps_and_share_count_gates(tmp_path, change):
    fin, scope = inputs(tmp_path, 2)
    path = tmp_path / 'annual'
    issuer = '0000000042'
    security = dict(ticker='EXAMPLE', cik=issuer, issuer_type=FOREIGN_US_REPORTING,
        security_type='ordinary_shares', identity_provider='sec_official_identity', identity_quality='verified')
    fin['plan'].update(issuer=issuer, security=security, identity_sha256=digest(security))
    title = 'Class A Registered Shares' if change == 'unproved_class' else 'Registered Shares'
    book = '''
      <xbrli:context id="balance"><xbrli:entity><xbrli:identifier scheme="https://www.sec.gov/CIK">42</xbrli:identifier>
          </xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period></xbrli:context>
      <xbrli:unit id="usd"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
      <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
      <ix:nonFraction name="g:NetIncomeLossAvailableToCommonStockholdersDiluted" unitRef="usd"
          contextRef="c" decimals="INF">100</ix:nonFraction>
      <ix:nonFraction name="g:WeightedAverageNumberOfDilutedSharesOutstanding" unitRef="shares"
          contextRef="c" decimals="INF">50</ix:nonFraction>
      <ix:nonFraction name="g:StockholdersEquity" unitRef="usd" contextRef="balance" decimals="INF">750</ix:nonFraction>
      <ix:nonFraction name="g:CommonStockSharesOutstanding" unitRef="shares"
          contextRef="balance" decimals="INF">75</ix:nonFraction>
      <ix:nonFraction name="g:PreferredStockSharesOutstanding" unitRef="shares"
          contextRef="balance" decimals="INF">0</ix:nonFraction>'''
    wire = path.read_bytes().replace(b'>Common Stock<', f'>{title}<'.encode()).replace(
        b'</html>', book.encode() + b'</html>')
    if change == 'missing_preferred_proof':
        wire = wire.replace(b'name="g:PreferredStockSharesOutstanding"', b'name="g:PreferredStockParValue"')
    if change == 'wrong_currency':
        wire = wire.replace(b'iso:USD', b'iso:CHF')
    path.write_bytes(wire)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(wire)
    for concept, metric, unit, value in [
        ('StockholdersEquity', 'common_equity', 'USD', 750),
        ('CommonStockSharesOutstanding', 'common_shares_outstanding', 'shares', 75),
    ]:
        candidate = deepcopy(scope['candidate_occurrences'][0])
        candidate.update(metric=metric, semantic='us-gaap:' + concept, unit=unit)
        candidate['source_occurrence'].update(start=None, val=value)
        scope['candidate_occurrences'].append(candidate)
    if change == 'wrong_identity':
        security = {**security, 'cik': '0000000099'}
    if change == 'wrong_amount':
        scope['candidate_occurrences'][0]['source_occurrence']['val'] = 5
        scope['candidate_occurrences'][-1]['source_occurrence']['val'] = 76
    result = official_methods(fin, scope, security, dict(currency='USD', price_basis='close'))
    good_eps = change in (None, 'missing_preferred_proof')
    assert result['PER']['qualified'] is good_eps
    assert result['PBR']['qualified'] is (change is None)
    assert not any(r['quote_basis_comparable'] for r in result.values())
    if good_eps:
        eps, = result['PER']['observations']
        assert result['PER']['value'] == 2
        assert eps['reported_components']['WeightedAverageNumberOfDilutedSharesOutstanding']['value'] == 50
    if change is None:
        assert result['PBR']['value'] == 10


@pytest.mark.parametrize('security_type', ['common_stock', 'ordinary_shares'])
@pytest.mark.parametrize('title,eligible', [
    ('Common Stock', True),
    ('Capital Stock, par value $.20 per share', True),
    ('Registered Shares, $0.01 par value per share', True),
    ('Subscription Receipts for Common Stock', False),
    ('Common Stock represented by Subscription Receipts', False),
    ('Depositary Receipts for Common Stock', False),
    ('Common Stock represented by Depositary Receipts', False),
    ('Certificates Representing Common Stock', False),
    ('Common Stock represented by Certificates', False),
])
def test_foreign_direct_historical_filing_requires_whole_share_title(
        tmp_path, security_type, title, eligible):
    # A valid current direct-share identity does not qualify a different
    # instrument named on an older filing used for its per-share denominator.
    fin, scope = inputs(tmp_path, 2)
    security = dict(ticker='EXAMPLE', cik='0000000042', issuer_type=FOREIGN_US_REPORTING,
        security_type=security_type, identity_provider='sec_official_identity', identity_quality='verified')
    fin['plan'].update(issuer=security['cik'], security=security, identity_sha256=digest(security))
    path = tmp_path / 'annual'
    wire = path.read_bytes().replace(b'>Common Stock<', f'>{title}<'.encode())
    path.write_bytes(wire)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(wire)

    methods = official_methods(fin, scope, security, dict(currency='USD', price_basis='close'))

    assert methods['PER']['qualified'] is eligible
    assert not any(row['quote_basis_comparable'] for row in methods.values())
    if eligible:
        assert methods['PER']['value'] == 2
        assert methods['PER']['observations'][0]['title'] == title
    else:
        for row in methods.values():
            assert not row['qualified']
            assert row['value'] is None
            assert row['observations'] == []
            assert 'FILING_COMMON_SECURITY_TITLE_AND_TRADING_SYMBOL_UNMATCHED' in row['reasons']


@pytest.mark.parametrize('mismatch', ['issuer', 'filing_receipt', 'currency'])
def test_foreign_primary_filing_cannot_qualify_companyfacts(tmp_path, mismatch):
    fin, scope = inputs(tmp_path, 2)
    assert sec_methods(fin, scope)['PER']['value'] == 2
    path = tmp_path / 'annual'
    original = path.read_bytes()
    old, new = {
        'issuer': (b'>42</xbrli:identifier>', b'>99</xbrli:identifier>'),
        'filing_receipt': (b'>2</ix:nonFraction>', b'>9</ix:nonFraction>'),
        'currency': (b'iso:USD', b'iso:CAD'),
    }[mismatch]
    assert old in original
    mixed = original.replace(old, new)
    path.write_bytes(mixed)
    if mismatch == 'filing_receipt':
        with pytest.raises(ValueError, match='raw_receipt_hash_mismatch'):
            sec_methods(fin, scope)
    else:
        fin['receipts'][0]['raw_sha256'] = sha256_bytes(mixed)
        assert not sec_methods(fin, scope)['PER']['qualified']


def test_no_interim_annualization_or_overlapping_quarter_sum():
    quarters=[('2025-01-01','2025-03-31'),('2025-04-01','2025-06-30'),
              ('2025-07-01','2025-09-30'),('2025-10-01','2025-12-31')]
    rows=[dict(period_start=a,period_end=b,metric='diluted_eps',role=period_role(a,b),
               accession='a',unit='USD/shares',title='Common Stock',value=1) for a,b in quarters]
    assert _ttm(rows,'2025-12-31')[1]=='FOUR_QUARTER_REPORTED_DILUTED_EPS'
    rows[-1]['accession']='b'
    assert _ttm(rows,'2025-12-31')==([], 'CROSS_FILING_SPLIT_COMPARABILITY_UNRESOLVED')
    rows[1]['period_start']='2025-03-30'
    assert not _ttm(rows,'2025-12-31')[0]


@pytest.mark.parametrize('variant,expected', [
    ('no', True), ('None', True), ('positive', False), ('unknown_namespace', False),
    ('wrong_unit', False), ('different_instant', False), ('different_context', False),
    ('competing_positive', False), ('unparsed_competitor', False), ('nil', False),
    ('rounded', False), ('missing', False), ('depositary', False),
])
def test_sec_tagged_zero_preferred_claim_requires_exact_original_evidence(tmp_path, variant, expected):
    fin, scope = inputs(tmp_path, 2)
    filing = fin['acquisition']['selected_filings'][0]
    issuer = '42'
    path = tmp_path / 'annual'
    uri = 'http://www.sec.gov/inlineXBRL/transformation/2015-08-31'
    if variant == 'unknown_namespace':
        uri = 'https://example.test/untrusted'
    def context(key, instant):
        return f'''<xbrli:context id="{key}"><xbrli:entity>
          <xbrli:identifier scheme="https://www.sec.gov/CIK">{issuer}</xbrli:identifier>
          </xbrli:entity><xbrli:period><xbrli:instant>{instant}</xbrli:instant></xbrli:period></xbrli:context>'''
    end = filing['reportDate']
    balance = context('balance', end)
    other = context('other', '2025-12-30' if variant == 'different_instant' else end)
    claim = dict(unitRef='usd' if variant == 'wrong_unit' else 'shares',
                 contextRef='other' if variant in ('different_instant', 'different_context') else 'balance',
                 decimals='-3' if variant == 'rounded' else 'INF', format='sec:numwordsen', id='pref-word')
    attributes = ' '.join(f'{k}="{v}"' for k, v in claim.items())
    if variant == 'nil':
        attributes += ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"'
    literal = {'None': 'None', 'positive': 'one'}.get(variant, 'no')
    text_claim = ('' if variant == 'missing' else
                  f'<ix:nonFraction name="g:PreferredStockSharesOutstanding" {attributes}>{literal}</ix:nonFraction>')
    if variant in ('competing_positive', 'unparsed_competitor'):
        competitor = '1' if variant == 'competing_positive' else 'one'
        fmt = '' if variant == 'competing_positive' else ' format="sec:numwordsen"'
        text_claim += ('<ix:nonFraction name="g:PreferredStockSharesOutstanding" unitRef="shares" '
                       f'contextRef="balance" id="competitor" decimals="INF"{fmt}>{competitor}</ix:nonFraction>')
    rows = f'''<div xmlns:sec="{uri}">{balance}{other}
      <xbrli:unit id="usd"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
      <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
      <ix:nonFraction name="g:StockholdersEquity" unitRef="usd" contextRef="balance" decimals="INF">750</ix:nonFraction>
      <ix:nonFraction name="g:CommonStockSharesOutstanding" unitRef="shares" contextRef="balance"
          decimals="INF">75</ix:nonFraction>{text_claim}</div>'''
    wire = path.read_bytes().replace(b'</html>', rows.encode() + b'</html>')
    path.write_bytes(wire)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(wire)
    for concept, metric, unit, value in (
        ('StockholdersEquity', 'common_equity', 'USD', 750),
        ('CommonStockSharesOutstanding', 'common_shares_outstanding', 'shares', 75),
    ):
        candidate = deepcopy(scope['candidate_occurrences'][0])
        candidate.update(metric=metric, semantic='us-gaap:' + concept, unit=unit)
        candidate['source_occurrence'].update(start=None, val=value)
        scope['candidate_occurrences'].append(candidate)
    methods = official_methods(fin, scope, {'security_type': 'adr' if variant == 'depositary' else 'common_stock'},
                               dict(currency='USD', price_basis='close'))
    book = methods['PBR']
    assert book['qualified'] is expected and book['value'] == (10 if expected else None)
    assert not book['quote_basis_comparable'] and book['simple_multiple'] is None
    if expected:
        equity = next(r for r in book['observations'] if r['metric'] == 'common_equity')
        assert equity['preferred_zero_sources'] == ['pref-word']


def test_rounding_precision_comes_from_the_specific_operands():
    row=lambda v,d:dict(value=Decimal(v),decimals=d)
    assert _eps_check(row('74.33','2'),row('84969000000','-6'),row('1143000000','-6'))=='CONSISTENT_WITH_REPORTED_PRECISION'
    assert _eps_check(row('74.50','2'),row('84969000000','-6'),row('1143000000','-6'))=='REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT'


def test_price_equality_only_on_last_bar_is_insufficient():
    day=date(2025,12,15)
    rows={}
    for i in range(8):
        rows[(day+timedelta(weeks=i)).isoformat()]={k:15 for k in ('open','high','low','close')}
    series={'adjusted_weekly':('a'*64,deepcopy(rows)),'unadjusted_weekly_valuation':('b'*64,rows)}
    price=dict(as_of_date=max(rows),currency='USD',current_price=15,price_basis='adjusted_close')
    item=dict(currency='USD',period_end='2025-12-31')
    assert _quote_basis(item,price,series) is None
    rows['2025-12-22']['close']=30
    assert _quote_basis(item,price,series)=='ADJUSTED_AND_UNADJUSTED_FILING_TO_QUOTE_BASIS_DIFFER'
    assert _quote_basis(item,dict(price,currency='EUR'),series)=='QUOTE_DENOMINATOR_CURRENCY_MISMATCH'


def test_issuer_bridge_has_no_share_conversion(tmp_path):
    fin,scope=inputs(tmp_path,10)
    methods=official_methods(fin,scope,{'security_type':'ads'},{},issuer_bridge={'issuer':'parent'})
    assert all(not r['qualified'] for r in methods.values())


def test_partial_week_uses_every_daily_session_and_bound_raw_week_ohlc():
    from app.services.filing_per_share import _current_week_key
    daily={'2026-11-30':dict(open=1, high=3, low=1, close=2),
           '2026-12-01':dict(open=2, high=4, low=2, close=3)}
    series={'target_session':'2026-12-01','market':'us','adjusted_daily':('a'*64,daily)}
    weekly={'2026-11-30':dict(open=1,high=4,low=1,close=3)}
    assert _current_week_key(series,'2026-12-01',weekly,3)=='2026-11-30'
    daily['2026-11-30']['high']=5
    assert _current_week_key(series,'2026-12-01',weekly,3) is None
