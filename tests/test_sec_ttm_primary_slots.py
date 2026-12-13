import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta

import httpx
import pytest

from app.services.bounded_financial_acquisition import (
    AcquisitionDenied, SystemicStop, collect, make_plan, sec_selection, sec_ttm_selection,
)
from app.services.bounded_financial_projection import project, verify_capture
from app.services.filing_per_share import official_methods
from app.services.fresh_valuation_capability import denominator_scope
from app.services.sealed_financial_reader import SealedFinancialReader
from app.services.sealed_financial_slots import financial_slots
from tests.test_r9_rev11_response_slots import CONFIG, OWNER, run_slots


IDENTITY = dict(ticker='FIXTURE', canonical_company_id='issuer', canonical_security_id='security',
                identity_provider='local', cik='123', issuer_type='domestic_us', security_type='common_stock')
PERIODS = [
    ('2025-07-01', '2025-09-30', '2025-11-06', '10-Q'),
    ('2025-10-01', '2025-12-31', '2026-02-11', '10-K'),
    ('2026-01-01', '2026-03-31', '2026-05-06', '10-Q'),
    ('2026-04-01', '2026-06-30', '2026-08-06', '10-Q'),
    ('2026-07-01', '2026-09-30', '2026-11-06', '10-Q'),
]
ACCS = [f'0000000123-26-{i:06d}' for i in range(1, 6)]
EXTRA = ACCS[1:4]


def policy(accessions=EXTRA, **changes):
    return make_plan(IDENTITY, market='us', cutoff=datetime.fromisoformat('2026-11-07T15:00:00+00:00'),
                     run_id='fresh-1', sec_ttm_accessions=accessions,
                     **({'maximum_retries_per_request': 0} | changes))


def responses():
    rows, values = [], []
    for (_, (start, end, filed, form)), a in zip(enumerate(PERIODS), ACCS, strict=True):
        rows.append(dict(form=form, accessionNumber=a, primaryDocument=a+'.htm',
                         filingDate=filed, reportDate=end, acceptanceDateTime=filed+'T15:00:00Z'))
        values.append(dict(start=start, end=end, filed=filed, accn=a, val=2, form=form))
    discovery = dict(cik='123', filings=dict(recent={k:[r[k] for r in rows] for k in rows[0]}, files=[]))
    facts = dict(cik='123', facts={'us-gaap': {'EarningsPerShareDiluted': {'units': {'USD/shares': values}}}})
    return discovery, facts


def shares(facts):
    return facts['facts']['us-gaap']['EarningsPerShareDiluted']['units']['USD/shares']


def ixbrl(start, end):
    return f'''<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:dei="http://xbrl.sec.gov/dei/2025"
        xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:iso="http://www.xbrl.org/2003/iso4217"
        xmlns:g="http://fasb.org/us-gaap/2025"><xbrli:context id="c"><xbrli:entity>
        <xbrli:identifier scheme="https://www.sec.gov/CIK">123</xbrli:identifier></xbrli:entity>
        <xbrli:period><xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate>
        </xbrli:period></xbrli:context><xbrli:unit id="per"><xbrli:divide>
        <xbrli:unitNumerator><xbrli:measure>iso:USD</xbrli:measure></xbrli:unitNumerator>
        <xbrli:unitDenominator><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unitDenominator>
        </xbrli:divide></xbrli:unit><ix:nonNumeric name="dei:TradingSymbol" contextRef="c">FIXTURE</ix:nonNumeric>
        <ix:nonNumeric name="dei:Security12bTitle" contextRef="c">Common Stock</ix:nonNumeric>
        <ix:nonFraction name="g:EarningsPerShareDiluted" contextRef="c" unitRef="per" decimals="INF">
        2</ix:nonFraction></html>'''.encode()


@pytest.mark.parametrize('variant', [
    'missing-q4', 'ytd-only', 'same-day-future', 'naive-acceptance', 'wrong-issuer',
    'partial-scope', 'duplicate-revision', 'current-annual',
])
def test_ttm_fetch_eligibility_does_not_synthesize_missing_periods(variant):
    discovery, facts = responses()
    p = policy(EXTRA[:2] if variant == 'partial-scope' else EXTRA)
    recent = discovery['filings']['recent']
    if variant == 'missing-q4':
        shares(facts).pop(1)
    elif variant == 'ytd-only':
        shares(facts)[3]['start'] = '2026-01-01'
    elif variant == 'same-day-future':
        recent['acceptanceDateTime'][3] = '2026-11-07T15:00:01Z'
    elif variant == 'naive-acceptance':
        recent['acceptanceDateTime'][3] = '2026-08-06T15:00:00'
    elif variant == 'wrong-issuer':
        facts['cik'] = '456'
    elif variant == 'duplicate-revision':
        shares(facts).append(dict(shares(facts)[3], val=3))
    elif variant == 'current-annual':
        recent['form'][-1] = '10-K'
        shares(facts)[-1].update(start='2025-10-01', form='10-K')
    selected = sec_selection(discovery, p)
    assert sec_ttm_selection(discovery, facts, p, selected) == []


def test_nomination_deduplicates_accessions_and_business_scope():
    discovery, facts = responses()
    shares(facts).append(deepcopy(shares(facts)[3]))
    selected = sec_selection(discovery, policy())
    result = sec_ttm_selection(discovery, facts, policy(), selected)
    assert [f['accessionNumber'] for f in result] == EXTRA
    assert all(f['role'] == 'ttm_operand' for f in result)
    assert [f['accessionNumber'] for f in selected] == [ACCS[4], ACCS[0]]


@pytest.mark.parametrize('accessions', [EXTRA + [ACCS[0]], [EXTRA[0]] * 2, ['arbitrary'], 'arbitrary'])
def test_ttm_plan_requires_exact_finite_accessions(accessions):
    with pytest.raises(AcquisitionDenied, match='sec_ttm_exact_accession_scope_required'):
        policy(accessions)


def test_legacy_budget_remains_four_and_no_retry_required_for_extra():
    assert policy(())['maximum_logical_requests'] == 4
    assert 'sec_ttm_accessions' not in policy(())
    with pytest.raises(AcquisitionDenied, match='sec_ttm_exact_accession_scope_required'):
        policy(maximum_retries_per_request=1)


def captured(tmp_path, variant):
    p = policy()
    discovery, facts = responses()
    if variant == 'not_selected':
        shares(facts).pop(1)
    slots = financial_slots(p, owner='test-owner', owner_sha256=OWNER, config_sha256=CONFIG)
    run = run_slots(tmp_path, slots)
    extra = [d for d in slots if d.response_binding and d.response_binding.kind == 'SEC_TTM_PRIMARY']
    assert len(extra) == 3 and all(not d.mandatory and d.max_transport_attempts == 1 for d in extra)
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if '/submissions/' in request.url.path:
            return httpx.Response(200, json=discovery)
        if '/companyfacts/' in request.url.path:
            return httpx.Response(200, json=facts)
        identifier = request.url.path.rsplit('/', 1)[1].removesuffix('.htm')
        if identifier == EXTRA[0]:
            if variant == 'redirect':
                return httpx.Response(301, headers={'location': 'https://www.sec.gov/unapproved'})
            if variant == 'timeout':
                raise httpx.ReadTimeout('fixture')
            if variant == 'missing_body':
                return httpx.Response(404)
        start, end, _, _ = PERIODS[ACCS.index(identifier)]
        return httpx.Response(200, content=ixbrl(start, end))

    reader = SealedFinancialReader(p, tmp_path/'owner', dispatcher=run,
                                   transport=httpx.MockTransport(respond), user_agent='PLAN_CREDENTIAL')
    return p, run, extra, calls, reader


@pytest.mark.parametrize('variant,expected', [('complete', 7), ('not_selected', 4), ('missing_body', 7)])
def test_sealed_ttm_owner_chain_preserves_business_and_split_proof(tmp_path, variant, expected):
    p, run, extra, calls, reader = captured(tmp_path, variant)
    acquisition = asyncio.run(collect(reader))
    verify_capture(p, acquisition, reader.output, reader.receipts)
    assert len(calls) == expected and len(calls) == len(set(calls))
    assert [f['accessionNumber'] for f in acquisition['selected_filings']] == [ACCS[4], ACCS[0]]
    assert len(acquisition['documents']) == 2
    assert len(acquisition['ttm_documents']) == {'complete':3, 'not_selected':0, 'missing_body':2}[variant]
    if variant != 'not_selected':
        receipts = run.results[extra[0].logical_request_id]['parent_receipts']
        assert set(receipts) == set(extra[0].response_binding.parents)
    inputs = dict(plan=p, acquisition=acquisition, directory=reader.output, receipts=reader.receipts)
    projection = project(p, acquisition, reader.output, reader.receipts)
    scoped = denominator_scope(projection, security=IDENTITY, source_inputs=inputs)
    quote = dict(currency='USD', price_basis='close', as_of_date='2026-11-06', current_price=50)
    result = official_methods(inputs, scoped['raw_source_projection'], IDENTITY, quote)['PER']
    assert not result['qualified']
    expected_reason = ('CROSS_FILING_SPLIT_COMPARABILITY_UNRESOLVED' if variant == 'complete'
                       else 'ANNUAL_OR_FOUR_CONTIGUOUS_SAME_SHARE_BASIS_QUARTERS_MISSING')
    assert expected_reason in result['reasons']
    if variant == 'complete':
        end = date.fromisoformat(quote['as_of_date'])
        week = {str(end - timedelta(days=7*i)): dict(open=49, high=52, low=48, close=50)
                for i in range(47)}
        series = dict(subject=('FIXTURE', 'security', 'fresh-1', quote['as_of_date']),
                      adjusted_weekly=('a'*64, week), unadjusted_weekly_valuation=('b'*64, week))
        qualified = official_methods(inputs, scoped['raw_source_projection'], IDENTITY, quote,
                                     price_basis_series=series)['PER']
        assert qualified['qualified'] and qualified['value'] == 8
        assert qualified['method'] == 'FOUR_QUARTER_REPORTED_DILUTED_EPS'
        modified = deepcopy(acquisition)
        modified['ttm_documents'][0]['url'] += '.unapproved'
        with pytest.raises(ValueError, match='ttm_document_owner_scope_mismatch'):
            verify_capture(p, modified, reader.output, reader.receipts)


@pytest.mark.parametrize('variant', ['redirect', 'timeout'])
def test_unconfirmed_ttm_transport_stops_without_another_request(tmp_path, variant):
    _, _, _, calls, reader = captured(tmp_path, variant)
    with pytest.raises(SystemicStop, match='sec_ttm_primary_outcome_unverified_or_redirected'):
        asyncio.run(collect(reader))
    assert len(calls) == 5 and len(set(calls)) == 5
