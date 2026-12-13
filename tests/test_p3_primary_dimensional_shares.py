from copy import deepcopy

import pytest

from app.services.filing_per_share import official_methods, sec_methods
from app.services.security_identity_service import FOREIGN_US_REPORTING
from app.services.security_valuation_basis import candidate_inventory
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest
from tests.test_official_filing_per_share import inputs


def _fixture(tmp_path, variant=None):
    fin, scope = inputs(tmp_path, value=2)
    security = dict(ticker='EXAMPLE', cik='0000000042', issuer_type=FOREIGN_US_REPORTING,
        security_type='ordinary_shares', exchange='NYSE', identity_provider='sec_official_identity',
        identity_quality='verified')
    if variant == 'ads':
        security['security_type'] = 'ads'
    fin['plan'].update(security=security, identity_sha256=digest(security))
    path = tmp_path / 'annual'
    wire = path.read_text().replace('>Common Stock<', '>Registered Shares, $0.01 par value per share<')
    wire = wire.replace('<html ', '<html xmlns:xbrldi="http://xbrl.org/2006/xbrldi" '
                        'xmlns:issuer="https://example.invalid/20251231" xmlns:fake="https://example.invalid/fake" ')
    exchange = 'NASDAQ' if variant == 'exchange' else 'NYSE'
    member = 'PreferredSharesMember' if variant == 'member' else 'RegisteredSharesMember'
    axis = 'fake:StatementEquityComponentsAxis' if variant == 'fake_axis' else 'g:StatementEquityComponentsAxis'
    instant = '<xbrli:instant>2025-12-31</xbrli:instant>'
    if variant == 'later':
        instant = '<xbrli:instant>2026-01-28</xbrli:instant>'
    if variant == 'not_instant':
        instant = '<xbrli:endDate>2025-12-31</xbrli:endDate>'
    count = 13 if variant == 'conflict' else 12
    add = f'''
        <ix:nonNumeric name="dei:SecurityExchangeName" contextRef="c">{exchange}</ix:nonNumeric>
        <xbrli:context id="balance"><xbrli:entity><xbrli:identifier scheme="https://www.sec.gov/CIK">42</xbrli:identifier>
          </xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period></xbrli:context>
        <xbrli:context id="count"><xbrli:entity><xbrli:identifier scheme="https://www.sec.gov/CIK">{43 if variant=='entity' else 42}</xbrli:identifier>
          <xbrli:segment><xbrldi:explicitMember dimension="{axis}">issuer:{member}</xbrldi:explicitMember></xbrli:segment>
          </xbrli:entity><xbrli:period>{instant}</xbrli:period></xbrli:context>
        <xbrli:unit id="usd"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
        <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
        <ix:nonFraction name="g:StockholdersEquity" unitRef="usd" id="equity" contextRef="balance" decimals="INF">240</ix:nonFraction>
        <ix:nonFraction name="g:CommonStockSharesOutstanding" unitRef="shares" id="s-1" contextRef="count" decimals="INF">12</ix:nonFraction>
        <ix:nonFraction name="g:CommonStockSharesOutstanding" unitRef="shares" id="s-2" contextRef="count" decimals="INF">{count}</ix:nonFraction>
    '''
    wire = wire.replace('</html>', add+'</html>').encode()
    path.write_bytes(wire)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(wire)
    if variant == 'identity_sha':
        fin['plan']['identity_sha256'] = 'd'*64
    for metric, concept, unit, value in [('common_equity', 'StockholdersEquity', 'USD', 240),
                                      *(([('common_shares_outstanding', 'CommonStockSharesOutstanding',
                                           'shares', 999)] if variant == 'companyfacts_conflict' else []))]:
        row = deepcopy(scope['candidate_occurrences'][0])
        row.update(metric=metric, semantic='us-gaap:'+concept, unit=unit, source_row_ordinal=1)
        row['source_occurrence'].pop('start')
        row['source_occurrence']['val'] = value
        scope['candidate_occurrences'].append(row)
    return fin, scope


def test_primary_class_count_observed_once_but_does_not_grant_bps(tmp_path):
    fin, scope = _fixture(tmp_path)
    methods = sec_methods(fin, scope)
    assert methods['PER']['value'] == 2
    book = methods['PBR']
    assert not book['qualified'] and book['value'] is None and book['simple_multiple'] is None
    assert book['reasons'] == ['COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED', 'EQUITY_SHARE_CONTEXT_MISMATCH']
    count, = (r for r in book['observations'] if r['metric'] == 'common_shares_outstanding')
    assert count['value'] == 12 and count['cells'] == ['s-1', 's-2']
    assert count['context_id'] == 'count' and count['period_end'] == '2025-12-31'
    inv, = (r for r in candidate_inventory(scope, methods=methods) if r['occurrence_id'] == count['occurrence_id'])
    assert inv['selected'] is False and inv['exclusion_reasons'] == ['COMMON_BOOK_METHOD_NOT_QUALIFIED']


@pytest.mark.parametrize('variant', ('later', 'not_instant', 'conflict', 'member', 'fake_axis',
    'entity', 'exchange', 'identity_sha', 'companyfacts_conflict', 'ads'))
def test_primary_fallback_never_overrides_mismatched_facts_or_identity(tmp_path, variant):
    fin, scope = _fixture(tmp_path, variant)
    methods = official_methods(fin, scope, fin['plan']['security'], {'currency': 'USD'})
    book = methods['PBR']
    assert not book['qualified'] and book['value'] is None
    assert not any(r['metric'] == 'common_shares_outstanding' for r in book['observations'])
