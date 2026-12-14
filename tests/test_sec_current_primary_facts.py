"""Current primary facts can fill an absent index, never override its conflicts."""
from copy import deepcopy

import pytest

from app.services.bounded_financial_acquisition import sec_base
from app.services.filing_per_share import sec_methods
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


def sample(tmp_path):
    filing = dict(form='10-K', role='current', accessionNumber='0000000042-26-000001',
                  reportDate='2025-12-31', filingDate='2026-02-01', primaryDocument='annual.htm')
    security = dict(ticker='EXAMPLE', cik='0000000042', issuer_type='domestic_us',
                    security_type='common_stock', identity_provider='sec_official_identity',
                    identity_quality='verified', exchange='NYSE')
    plan = dict(ticker='EXAMPLE', issuer='42', provider='sec_edgar', cutoff='2026-02-09T00:00:00Z',
                security=security, identity_sha256=digest(security))
    raw = b'''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
      xmlns:x="http://www.xbrl.org/2003/instance" xmlns:iso="http://www.xbrl.org/2003/iso4217"
      xmlns:d="http://xbrl.sec.gov/dei/2025" xmlns:g="http://fasb.org/us-gaap/2025"
      xmlns:dim="http://xbrl.org/2006/xbrldi">
      <x:context id="c"><x:entity><x:identifier scheme="http://www.sec.gov/CIK">42</x:identifier>
      </x:entity><x:period><x:startDate>2025-01-01</x:startDate><x:endDate>2025-12-31</x:endDate></x:period></x:context>
      <x:context id="b"><x:entity><x:identifier scheme="http://www.sec.gov/CIK">42</x:identifier>
      </x:entity><x:period><x:instant>2025-12-31</x:instant></x:period></x:context>
      <x:unit id="per"><x:divide><x:unitNumerator><x:measure>iso:USD</x:measure></x:unitNumerator>
      <x:unitDenominator><x:measure>x:shares</x:measure></x:unitDenominator></x:divide></x:unit>
      <x:unit id="usd"><x:measure>iso:USD</x:measure></x:unit>
      <x:unit id="shares"><x:measure>x:shares</x:measure></x:unit>
      <ix:nonNumeric name="d:Security12bTitle" contextRef="c">Common Stock</ix:nonNumeric>
      <ix:nonNumeric name="d:TradingSymbol" contextRef="c">EXAMPLE</ix:nonNumeric>
      <ix:nonNumeric name="d:SecurityExchangeName" contextRef="c">NYSE</ix:nonNumeric>
      <ix:nonFraction id="eps" name="g:EarningsPerShareDiluted" unitRef="per" contextRef="c" decimals="2">2</ix:nonFraction>
      <ix:nonFraction id="income" name="g:NetIncomeLossAvailableToCommonStockholdersDiluted" unitRef="usd" contextRef="c" decimals="INF">100</ix:nonFraction>
      <ix:nonFraction id="weight" name="g:WeightedAverageNumberOfDilutedSharesOutstanding" unitRef="shares" contextRef="c" decimals="INF">50</ix:nonFraction>
      <ix:nonFraction id="equity" name="g:StockholdersEquity" unitRef="usd" contextRef="b" decimals="INF">750</ix:nonFraction>
      <ix:nonFraction id="stock" name="g:CommonStockSharesOutstanding" unitRef="shares" contextRef="b" decimals="INF">75</ix:nonFraction>
      <ix:nonFraction id="preferred" name="g:PreferredStockSharesOutstanding" unitRef="shares" contextRef="b" decimals="INF">0</ix:nonFraction>
      </html>'''
    path = tmp_path / 'annual'
    path.write_bytes(raw)
    return dict(plan=plan, directory=tmp_path, receipts=[dict(artifact='annual', raw_sha256=sha256_bytes(raw))],
                acquisition=dict(selected_filings=[filing], documents=[dict(filing=filing, artifact='annual',
                    url=sec_base(plan, filing)+'annual.htm')])), dict(candidate_occurrences=[])


def rewrite(fin, transform):
    path = fin['directory'] / 'annual'
    raw = transform(path.read_bytes())
    path.write_bytes(raw)
    fin['receipts'][0]['raw_sha256'] = sha256_bytes(raw)


def cf(value=2, **changes):
    row = dict(accn='0000000042-26-000001', filed='2026-02-01', start='2025-01-01', end='2025-12-31', val=value)
    row.update(changes)
    return dict(metric='diluted_eps', semantic='us-gaap:EarningsPerShareDiluted', unit='USD/shares',
                raw_sha256='c'*64, source_row_ordinal=0, source_occurrence=row)


def test_current_primary_missing_from_index_retains_explicit_provenance(tmp_path):
    fin, scope = sample(tmp_path)
    result = sec_methods(fin, scope)
    assert result['PER']['value'] == 2
    assert result['PBR']['value'] == 10
    for method in result.values():
        assert method['qualified'] and not method['quote_basis_comparable']
        assert method['simple_multiple'] is None
        assert method['evidence_refs'] == [fin['receipts'][0]['raw_sha256']]
        assert all(x['source_kind'] == 'PRIMARY_INLINE_CURRENT_FACT' for x in method['observations'])
        assert all(x['cell'] in x['cells'] and x['primary_sha256'] == x['source_sha256']
                   for x in method['observations'])
    assert not scope['candidate_occurrences']


@pytest.mark.parametrize('old,new', [
    (b'>42</x:identifier>', b'>99</x:identifier>'),
    (b'>Common Stock<', b'>Class A Common Stock<'),
    (b'>NYSE<', b'>NASDAQ<'),
    (b'iso:USD', b'iso:CAD'),
    (b'2025-12-31', b'2025-12-30'),
    (b'name="g:EarningsPerShareDiluted"', b'name="g:AdjustedEarningsPerShareDiluted"'),
    (b'decimals="2">2<', b'decimals="2">NaN<'),
    (b'decimals="2">2<', b'decimals="2">INF<'),
    (b'id="eps"', b'precision="3" id="eps"'),
    (b'id="eps"', b'id=""'),
])
def test_unproven_primary_cannot_replace_missing_companyfacts(tmp_path, old, new):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(old, new))
    assert not sec_methods(fin, scope)['PER']['qualified']


@pytest.mark.parametrize('change', ['identity_hash', 'adr', 'prior', 'wrong_url', 'duplicate_document'])
def test_primary_admission_requires_existing_identity_and_exact_current_document(tmp_path, change):
    fin, scope = sample(tmp_path)
    if change == 'identity_hash':
        fin['plan']['identity_sha256'] = '0'*64
    elif change == 'adr':
        fin['plan']['security']['adr_ratio'] = 2
        fin['plan']['identity_sha256'] = digest(fin['plan']['security'])
    elif change == 'prior':
        fin['acquisition']['selected_filings'][0]['role'] = 'prior'
    elif change == 'wrong_url':
        fin['acquisition']['documents'][0]['url'] += '-different'
    else:
        fin['acquisition']['documents'].append(deepcopy(fin['acquisition']['documents'][0]))
    assert not sec_methods(fin, scope)['PER']['qualified']


@pytest.mark.parametrize('row', [cf(9), cf(2, accn='newer', filed='2026-02-08'),
                                {**cf(2), 'unit': 'CAD/shares'}])
def test_primary_cannot_override_known_companyfacts_conflict_or_newer_version(tmp_path, row):
    fin, scope = sample(tmp_path)
    scope['candidate_occurrences'] = [deepcopy(row)]
    assert not sec_methods(fin, scope)['PER']['qualified']


def test_ordinary_companyfacts_join_is_unchanged(tmp_path):
    fin, scope = sample(tmp_path)
    scope['candidate_occurrences'] = [cf()]
    eps = sec_methods(fin, scope)['PER']
    assert eps['value'] == 2 and len(eps['observations']) == 1
    assert 'source_kind' not in eps['observations'][0]
    assert 'c'*64 in eps['evidence_refs']


@pytest.mark.parametrize('value,cell,unit,eligible', [
    ('2', 'repeat', 'per', True), ('3', 'repeat', 'per', False),
    ('NaN', 'repeat', 'per', False), ('2', 'eps', 'per', False),
    ('2', 'repeat', 'usd', False),
])
def test_duplicate_facts_must_be_unique_identical_supported_observations(tmp_path, value, cell, unit, eligible):
    fin, scope = sample(tmp_path)
    extra = (f'<ix:nonFraction id="{cell}" name="g:EarningsPerShareDiluted" unitRef="{unit}" '
             f'contextRef="c" decimals="2">{value}</ix:nonFraction>').encode()
    rewrite(fin, lambda raw: raw.replace(b'</html>', extra+b'</html>'))
    result = sec_methods(fin, scope)['PER']
    assert result['qualified'] is eligible
    if eligible:
        assert len(result['observations']) == 1
        assert result['observations'][0]['cells'] == ['eps', 'repeat']


def test_preferred_claim_and_eps_precision_gates_still_apply(tmp_path):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(b'contextRef="b" decimals="INF">0', b'contextRef="b" decimals="INF">1')
            .replace(b'contextRef="c" decimals="INF">100', b'contextRef="c" decimals="INF">200'))
    result = sec_methods(fin, scope)
    assert not result['PBR']['qualified']
    assert 'COMMON_EQUITY_PREFERRED_ATTRIBUTION_UNRESOLVED' in result['PBR']['reasons']
    assert not result['PER']['qualified']
    assert 'REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT' in result['PER']['reasons']


def test_quarter_primary_does_not_invent_a_ttm_denominator(tmp_path):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(b'<x:startDate>2025-01-01', b'<x:startDate>2025-10-01'))
    eps = sec_methods(fin, scope)['PER']
    assert not eps['qualified'] and eps['value'] is None
    assert len(eps['observations']) == 1 and eps['observations'][0]['role'] == 'QUARTER'
    assert 'ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING' in eps['reasons']


def test_duplicate_precision_cannot_hide_an_exact_eps_conflict(tmp_path):
    fin, scope = sample(tmp_path)
    extra = b'<ix:nonFraction id="exact" name="g:EarningsPerShareDiluted" unitRef="per" contextRef="c" decimals="INF">2</ix:nonFraction>'
    rewrite(fin, lambda raw: raw.replace(b'contextRef="c" decimals="INF">100', b'contextRef="c" decimals="INF">100.1')
            .replace(b'</html>', extra+b'</html>'))
    eps = sec_methods(fin, scope)['PER']
    assert not eps['qualified']
    assert 'REPORTED_EPS_AND_ATTRIBUTABLE_OPERANDS_CONFLICT' in eps['reasons']


@pytest.mark.parametrize('context_change', ['class', 'duplicate_period', 'duplicate_context'])
def test_primary_context_must_be_unambiguous_entity_period_and_class(tmp_path, context_change):
    fin, scope = sample(tmp_path)
    def change(raw):
        if context_change == 'class':
            return raw.replace(b'</x:entity>', b'<x:segment><dim:explicitMember dimension="g:StatementClassOfStockAxis">g:CommonClassBMember</dim:explicitMember></x:segment></x:entity>')
        if context_change == 'duplicate_period':
            return raw.replace(b'<x:endDate>2025-12-31</x:endDate>', b'<x:endDate>2025-12-31</x:endDate><x:endDate>2025-12-31</x:endDate>')
        context = raw[raw.index(b'<x:context id="c">'):raw.index(b'</x:context>')+len(b'</x:context>')]
        return raw.replace(b'</html>', context+b'</html>')
    rewrite(fin, change)
    assert not sec_methods(fin, scope)['PER']['qualified']


@pytest.mark.parametrize('old,new', [
    (b'</x:divide></x:unit>', b'</x:divide><x:invalid/></x:unit>'),
    (b'</x:unitNumerator>', b'<x:invalid/></x:unitNumerator>'),
    (b'<x:measure>iso:USD</x:measure></x:unitNumerator>', b'<x:measure>iso:USD<x:invalid/></x:measure></x:unitNumerator>'),
])
def test_primary_requires_exact_supported_unit_structure(tmp_path, old, new):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(old, new))
    assert not sec_methods(fin, scope)['PER']['qualified']


@pytest.mark.parametrize('concept,value,unit', [
    ('NetIncomeLossAvailableToCommonStockholdersDiluted', '200', 'usd'),
    ('NetIncomeLossAvailableToCommonStockholdersDiluted', 'NaN', 'usd'),
    ('NetIncomeLossAvailableToCommonStockholdersDiluted', '100', 'shares'),
    ('WeightedAverageNumberOfDilutedSharesOutstanding', '0', 'shares'),
])
def test_asserted_conflicting_or_invalid_eps_operand_cannot_disappear(tmp_path, concept, value, unit):
    fin, scope = sample(tmp_path)
    extra = (f'<ix:nonFraction id="operand-repeat" name="g:{concept}" unitRef="{unit}" '
             f'contextRef="c" decimals="INF">{value}</ix:nonFraction>').encode()
    rewrite(fin, lambda raw: raw.replace(b'</html>', extra+b'</html>'))
    eps = sec_methods(fin, scope)['PER']
    assert not eps['qualified']
    assert 'PRIMARY_EPS_OPERANDS_UNRESOLVED' in eps['reasons']
    assert concept in eps['observations'][0]['unresolved_component_concepts']


def test_missing_optional_operands_do_not_veto_a_reported_primary_eps(tmp_path):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(b'name="g:NetIncomeLossAvailableToCommonStockholdersDiluted"', b'name="g:UnrelatedIncome"')
            .replace(b'name="g:WeightedAverageNumberOfDilutedSharesOutstanding"', b'name="g:UnrelatedCount"'))
    eps = sec_methods(fin, scope)['PER']
    assert eps['qualified'] and eps['value'] == 2
    assert eps['observations'][0]['reported_components'] == {}


@pytest.mark.parametrize('shares', ['75.5', '0', '9007199254740993'])
def test_primary_outstanding_count_is_positive_integral_and_float_exact(tmp_path, shares):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(b'contextRef="b" decimals="INF">75',
                                        f'contextRef="b" decimals="INF">{shares}'.encode()))
    bps = sec_methods(fin, scope)['PBR']
    assert not bps['qualified'] and bps['value'] is None
    assert 'SAME_INSTANT_OUTSTANDING_COMMON_SHARES_UNPROVEN' in bps['reasons']


def test_rounded_integral_outstanding_count_retains_reported_precision(tmp_path):
    fin, scope = sample(tmp_path)
    rewrite(fin, lambda raw: raw.replace(b'contextRef="b" decimals="INF">75', b'contextRef="b" decimals="-1">75'))
    bps = sec_methods(fin, scope)['PBR']
    assert bps['qualified'] and bps['value'] == 10
    shares = next(x for x in bps['observations'] if x['metric'] == 'common_shares_outstanding')
    assert shares['reported_decimals'] == '-1'


@pytest.mark.parametrize('quarter', [False, True])
def test_primary_facts_reach_inventory_basis_and_current_view_with_actual_periods(tmp_path, quarter):
    from app.services.current_fresh_valuation import CurrentValuationView
    from app.services.security_valuation_basis import candidate_inventory, unresolved_basis

    fin, scope = sample(tmp_path)
    if quarter:
        rewrite(fin, lambda raw: raw.replace(b'<x:startDate>2025-01-01', b'<x:startDate>2025-10-01'))
    methods = sec_methods(fin, scope)
    inventory = candidate_inventory(scope, methods=methods)
    assert len(inventory) == 3
    eps = next(r for r in inventory if r['metric'] == 'diluted_eps')
    assert eps['period_type'] == ('QUARTER' if quarter else 'ANNUAL')
    assert eps['period_start'] == ('2025-10-01' if quarter else '2025-01-01')
    assert eps['selected'] is (not quarter)
    for row in inventory:
        assert row['source_sha256'] == fin['receipts'][0]['raw_sha256']
    selected = {r['occurrence_id'] for r in inventory if r['selected']}
    assert selected == {ref for method in methods.values() if method['qualified'] for ref in method['occurrence_ids']}

    security = {**fin['plan']['security'], 'canonical_security_id': 'NYSE:EXAMPLE'}
    # Synthetic price context exercises only the real downstream binding
    # validator. No official method is granted quote comparability by this test.
    price = dict(currency='USD', current_price=10, price_basis='close', as_of_date='2026-02-08')
    def view(rows):
        basis = unresolved_basis(ticker='EXAMPLE', run_id='offline-fixture', security=security,
                                 price=price, inventory=rows, methods=methods)
        return CurrentValuationView(ticker='EXAMPLE', security_id='NYSE:EXAMPLE', run_id='offline-fixture',
            currency='USD', price=10, price_session=price['as_of_date'], price_basis='close',
            price_context_sha256=digest(price), security_sha256=digest(security),
            financial_projection_sha256=digest({}), owner_output_sha256=digest({}), metrics=(),
            security_basis_receipt=basis, denominator_candidate_inventory=tuple(rows), official_per_share=methods)
    result = view(inventory)
    assert result.security_basis_receipt.status == 'FILING_DENOMINATOR_QUALIFIED'
    assert not any(r['quote_basis_comparable'] or r['simple_multiple'] is not None for r in result.official_per_share.values())
    with pytest.raises(ValueError, match='official_denominator_selected_occurrence_mismatch'):
        view([])
