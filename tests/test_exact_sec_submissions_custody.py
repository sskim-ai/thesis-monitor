"""Focused tests for the new exact pre-admission SEC custody boundary."""
import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.exact_research_source import ExactResearchSourceRefusal, discover_identity, shared_identity_route
from app.services.unified_source_policy import UnifiedSourcePolicy
from tests.rev8_source_fixtures import POLICY
from tests.test_exact_research_shared_identity import _pin, _scope, _shared_kr, _shared_us


CIK = '0000001234'
SUBMISSIONS = f'https://data.sec.gov/submissions/CIK{CIK}.json'
SETTINGS = SimpleNamespace(sec_user_agent='fixture@example.invalid')


@pytest.fixture
def case(tmp_path):
    now, scope, approval = _scope('us', 'XACT')
    routing = _shared_us(tmp_path, now, scope.ticker)
    root = tmp_path/'sec-submissions'
    body, receipt = root/f'CIK{CIK}.json', root/f'CIK{CIK}.receipt.json'
    directory = tmp_path/'request'
    directory.mkdir()
    yield scope, approval, {'identity_routing': routing}, body, receipt, directory
    registration.revoke_approval(approval)


def _cover(ticker):
    fields = dict(EntityCentralIndexKey=CIK, DocumentType='10-K',
        EntityRegistrantName='Synthetic Shared Co', TradingSymbol=ticker, Security12bTitle='Common stock',
        SecurityExchangeName='Nasdaq')
    return ''.join(f'<ix:nonNumeric name="dei:{key}" contextRef="identity">{value}</ix:nonNumeric>'
                   for key, value in fields.items())


def _discover(case, respond, *, scope=None):
    old_scope, approval, policy, _, _, directory = case
    return asyncio.run(discover_identity(scope or old_scope, policy, approval=approval,
        directory=directory, settings=SETTINGS, inner=httpx.MockTransport(respond)))


def test_wholly_absent_cik_is_preserved_before_cover_and_admits_two_calls(case):
    scope, approval, policy, body, receipt, _ = case
    original = body.read_bytes()
    body.unlink()
    receipt.unlink()
    seen = []

    def respond(request):
        seen.append(str(request.url))
        if len(seen) == 1:
            assert not body.exists()
            return httpx.Response(200, content=original)
        assert body.read_bytes() == original and receipt.is_file()
        return httpx.Response(200, text=_cover(scope.ticker))

    security, official = _discover(case, respond)
    assert seen == [SUBMISSIONS, 'https://www.sec.gov/Archives/edgar/data/1234/000000123426000001/annual.htm']
    assert official['identity_http'] == {'sec_edgar': 2}
    route = shared_identity_route(scope, policy)
    assert route['sec_submissions']['original_receipt']['sha256'] == official['submissions_discovery_receipt_sha256']
    rules = UnifiedSourcePolicy(POLICY.allowed_providers | {'sec_official_identity'})
    owner = exact.issue(approval=approval, scope=scope, security=security, official_receipt=official,
                        source_generation='sec-custody-approval', policy=rules)
    try:
        assert exact.data(owner)[1]['official_receipt']['identity_http'] == {'sec_edgar': 2}
    finally:
        exact.close(owner)


@pytest.mark.parametrize('bad', ['changed_body', 'half_pair', 'orphan_original', 'after_cutoff', 'wrong_exchange'])
def test_invalid_retained_inputs_are_not_network_misses(case, bad):
    scope, _, _, body, receipt, _ = case
    if bad == 'changed_body':
        body.write_bytes(b'{}')
    elif bad == 'half_pair':
        receipt.unlink()
    elif bad == 'orphan_original':
        body.unlink()
        receipt.unlink()
        body.with_suffix('.original-receipt.json').write_bytes(b'{}')
    elif bad == 'after_cutoff':
        r = json.loads(receipt.read_bytes())
        r['captured_at'] = (scope.analysis_as_of + timedelta(seconds=1)).isoformat()
        receipt.write_text(json.dumps(r))
    else:
        from hashlib import sha256
        r, payload = json.loads(receipt.read_bytes()), json.loads(body.read_bytes())
        payload['exchanges'] = ['NYSE']
        body.write_bytes(json.dumps(payload).encode())
        r['raw_sha256'] = sha256(body.read_bytes()).hexdigest()
        receipt.write_text(json.dumps(r))
    with pytest.raises(ExactResearchSourceRefusal) as error:
        _discover(case, lambda _: pytest.fail('invalid retained inputs must not use HTTP'))
    assert error.value.accounting['physical_http'] == 0


def test_missing_cik_with_no_approved_reserve_does_not_send(case):
    scope, _, _, body, receipt, _ = case
    body.unlink()
    receipt.unlink()
    caps = dict(scope.provider_caps, sec_edgar=2)
    scope = scope.model_copy(update=dict(provider_caps=caps, max_http=sum(caps.values())))
    with pytest.raises(ExactResearchSourceRefusal, match='IDENTITY_PROVIDER_BUDGET_REQUIRED'):
        _discover(case, lambda _: pytest.fail('insufficient reserve must not use HTTP'), scope=scope)


@pytest.mark.parametrize('kind', ['rate_limited', 'wrong_issuer'])
def test_new_submissions_rejected_before_cover_without_shared_publication(case, kind):
    _, _, _, body, receipt, _ = case
    body.unlink()
    receipt.unlink()
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if kind == 'rate_limited':
            return httpx.Response(429)
        return httpx.Response(200, json={'cik': 4321, 'tickers': ['XACT'], 'exchanges': ['Nasdaq']})

    with pytest.raises(ExactResearchSourceRefusal) as error:
        _discover(case, respond)
    assert calls == [SUBMISSIONS] and error.value.accounting['provider_http'] == {'sec_edgar': 1}
    assert not body.exists() and not receipt.exists()


def test_kr_preferred_listing_without_dart_issuer_relation_is_explicitly_limited(tmp_path):
    now, scope, approval = _scope('kr', '123455')
    try:
        routing = _shared_kr(tmp_path, now, '123450')
        listing = tmp_path/'kr-listing.json'
        raw = json.loads(listing.read_bytes())
        raw['securities'][0].update(ticker=scope.ticker, canonical_security_id='KOSPI:'+scope.ticker,
                                    security_type='preferred_stock', share_class='preferred')
        routing['kr']['listing_catalog'] = _pin(listing, raw, now)
        with pytest.raises(ExactResearchSourceRefusal, match='KR_ISSUER_RELATION_UNPROVEN') as error:
            shared_identity_route(scope, {'identity_routing':routing})
        assert error.value.accounting['physical_http'] == 0
    finally:
        registration.revoke_approval(approval)
