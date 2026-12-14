"""Direct provider fields can support labelled inference without official reproof."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json

import pytest

from app.services.provider_native_valuation_snapshot import (
    FINNHUB_BASE,
    INPUT_CONTRACT,
    KIWOOM_ROUTE,
    derive_provider_snapshots,
    provider_reference_context,
    provider_reported_value_inputs,
)
from app.services.security_identity_service import FOREIGN_US_REPORTING
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest


AT = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
PRICE_SESSION = date(2026, 12, 11)


class _OfflinePolicy:
    def require(self, provider):
        assert provider in {'finnhub', 'kiwoom_rest'}


def _case(provider='finnhub', *, values=None, body_changes=None, security_changes=None,
          profile_changes=None):
    """Build raw responses through the production admission and identity path."""
    kr = provider == 'kiwoom'
    security = dict(ticker='123456' if kr else 'SYNTH',
        canonical_security_id='KRX:123456' if kr else 'NYSE:SYNTH',
        company_name='Synthetic Ordinary Company', exchange='KRX' if kr else 'NYSE',
        country='KR' if kr else 'US', currency='KRW' if kr else 'USD',
        security_type='common_stock', share_class=None, issuer_type='domestic_us',
        cik='0000000042')
    security.update(security_changes or {})
    ticker = security['ticker']

    def part(body, request):
        raw = json.dumps(body, sort_keys=True, allow_nan=False).encode()
        return dict(raw=raw, receipt=dict(provider=provider, run_id='offline-provider-method',
            security_sha256=digest(security), source_sha256=sha256_bytes(raw),
            acquisition_class='FRESH_CURRENT_RUN', http_status=200, request=request,
            cache_reused=False, requested_at=(AT+timedelta(seconds=1)).isoformat(),
            received_at=(AT+timedelta(seconds=2)).isoformat()))

    if kr:
        body = dict(return_code=0, stk_cd=ticker, stk_nm=security['company_name'],
                    per='15', pbr='2', eps='5.5', bps='40')
        body.update(values or {})
        metric_request = dict(method='POST', route=KIWOOM_ROUTE, api_id='ka10001',
                              body=dict(stk_cd=ticker))
        list_request = dict(method='POST', route=KIWOOM_ROUTE, api_id='ka10099',
                            body=dict(mrkt_tp='0'), continuation={})
        identity = dict(market_type='0', list_pages=[part(dict(return_code=0, list=[
            dict(code=ticker, name=security['company_name'], marketCode='0', marketName='KOSPI')]),
            list_request)])
    else:
        metrics = dict(peTTM=15, pbQuarterly=2, epsTTM=5.5, bookValuePerShareQuarterly=40)
        metrics.update(values or {})
        body = dict(symbol=ticker, metric=metrics)
        metric_request = dict(method='GET', route=FINNHUB_BASE+'metric',
                              params=dict(symbol=ticker, metric='all'))
        profile = dict(ticker=ticker, exchange='NYSE', currency='USD')
        profile.update(profile_changes or {})
        identity = dict(profile=part(profile, dict(method='GET', route=FINNHUB_BASE+'profile2',
                                                 params=dict(symbol=ticker))))
    body.update(body_changes or {})
    inputs = dict(part(body, metric_request), contract=INPUT_CONTRACT, policy=_OfflinePolicy(),
                  run_started_at=AT, cutoff=AT+timedelta(seconds=3), identity_inputs=identity)
    snapshots = derive_provider_snapshots(inputs, security=security, run_id='offline-provider-method')
    reference = provider_reference_context(inputs, snapshots, currency=security['currency'],
                                           as_of=PRICE_SESSION)
    return security, inputs, snapshots, reference


def _project(case):
    security, _, snapshots, reference = case
    return provider_reported_value_inputs(reference, snapshots,
        security_id=security['canonical_security_id'], currency=security['currency'],
        as_of=PRICE_SESSION)


def test_direct_finnhub_values_enter_conditional_review_with_explicit_observation_basis():
    case = _case()
    _, inputs, snapshots, reference = case
    before = deepcopy(reference)
    rows = _project(case)
    assert [(r['field'], r['value'], r['period_basis'], r['scenario_use']) for r in rows] == [
        ('epsTTM', 5.5, 'PROVIDER_TTM', 'CONDITIONAL_REVIEW'),
        ('bookValuePerShareQuarterly', 40, 'PROVIDER_QUARTERLY', 'CONDITIONAL_REVIEW')]
    for row in rows:
        assert row['period_end'] is None
        assert row['observed_on'] == '2026-12-14'  # Not the price session or a fiscal date.
        assert row['observed_on_basis'] == 'PROVIDER_RETRIEVAL_DATE'
        assert row['metric_asof'] is None
        assert row['raw_sha256'] == sha256_bytes(inputs['raw'])
        assert row['source_receipt_sha256'] == digest(inputs['receipt'])
        assert row['snapshot_sha256'] == [s.snapshot_sha256 for s in snapshots]
        assert row['origin'] == 'PROVIDER_REPORTED_VALUE'
        assert row['official_reproof'] is False
        assert row['own_denominator_basis_resolved'] is False
        assert 'EXACT_PERIOD_END_NOT_REPORTED' in row['limitation_codes']
    assert reference == before
    assert provider_reference_context(inputs, snapshots, currency='USD',
                                      as_of=PRICE_SESSION) == before


def test_kiwoom_unspecified_period_is_retained_only_for_sensitivity():
    rows = _project(_case('kiwoom'))
    assert [r['value'] for r in rows] == [5.5, 40]
    assert {r['scenario_use'] for r in rows} == {'SENSITIVITY_ONLY'}
    assert {r['period_basis'] for r in rows} == {'PROVIDER_PERIOD_UNSPECIFIED'}
    assert all('PROVIDER_DENOMINATOR_PERIOD_UNSPECIFIED' in r['limitation_codes'] for r in rows)


@pytest.mark.parametrize('value', [0, -1.25])
def test_nonpositive_direct_observation_is_not_lost_or_promoted(value):
    rows = _project(_case(values=dict(epsTTM=value)))
    assert rows[0]['value'] == value
    assert rows[0]['scenario_use'] == 'UNAVAILABLE_NONPOSITIVE'
    assert 'NONPOSITIVE_PROVIDER_VALUE' in rows[0]['limitation_codes']
    assert rows[1]['scenario_use'] == 'CONDITIONAL_REVIEW'


@pytest.mark.parametrize('value', [None, '', True, 'NaN', 'Infinity', 'not-a-number'])
def test_invalid_direct_value_is_not_reconstructed_from_ratio(value):
    rows = _project(_case(values=dict(epsTTM=value)))
    assert [r['field'] for r in rows] == ['bookValuePerShareQuarterly']


@pytest.mark.parametrize('value', [None, 0, -4])
def test_missing_or_nonmeaningful_native_ratios_do_not_remove_positive_direct_values(value):
    case = _case(values=dict(peTTM=value, pbQuarterly=value))
    assert all(not s.display_eligible for s in case[2])
    assert {r['scenario_use'] for r in _project(case)} == {'CONDITIONAL_REVIEW'}


@pytest.mark.parametrize('changes', [dict(stale=True), dict(cached=True),
    dict(metricAsOf='2026-12-01'), dict(currency='CHF'), dict(shareClass='Class B'),
    dict(symbol='OTHER')])
def test_unadmitted_source_context_does_not_gain_denominator_use(changes):
    case = _case(body_changes=changes)
    assert case[3] is None
    assert _project(case) == ()


def test_admitted_direct_registered_share_uses_the_same_generic_projection():
    rows = _project(_case(security_changes=dict(security_type='ordinary_shares',
        issuer_type=FOREIGN_US_REPORTING, identity_provider='sec_official_identity',
        identity_quality='verified')))
    assert len(rows) == 2 and all(r['scenario_use'] == 'CONDITIONAL_REVIEW' for r in rows)


@pytest.mark.parametrize('changes', [dict(security_type='ads', issuer_type='adr'),
    dict(security_type='ordinary_shares', issuer_type='unknown_foreign')])
def test_depositary_or_unresolved_direct_share_cannot_be_promoted(changes):
    assert _project(_case(security_changes=changes)) == ()


def test_no_fiscal_date_is_inferred_from_same_valued_series_or_metric_asof():
    rows = _project(_case(body_changes=dict(metricAsOf='2026-12-14', series=dict(quarterly={
        'eps': [dict(period='2026-09-30', v=5.5)],
        'bookValuePerShare': [dict(period='2026-09-30', v=40)]}))))
    assert all(r['period_end'] is None and r['metric_asof'] == '2026-12-14' for r in rows)


@pytest.mark.parametrize('key,value', [('raw_sha256', '0'*64),
    ('source_receipt_sha256', '0'*64), ('snapshot_sha256', []),
    ('retrieval_timestamp', '2026-12-01T00:00:00+00:00'), ('currency', 'CHF'),
    ('security_id', 'NYSE:OTHER'), ('run_id', 'other-run'), ('as_of', '2026-12-12')])
def test_reference_source_and_scope_mutations_are_rejected(key, value):
    case = _case()
    case[3][key] = value
    with pytest.raises(ValueError, match='provider_reported_reference_binding_mismatch'):
        _project(case)


@pytest.mark.parametrize('key,value', [('period', 'FY1'), ('period_end', '2026-09-30'),
    ('metric', 'PBR'), ('ref_id', 'unrelated-row'), ('currency', 'KRW'),
    ('own_denominator_basis_resolved', True), ('value', True)])
def test_direct_period_identity_and_official_status_cannot_be_relabeled(key, value):
    case = _case()
    case[3]['direct'][0][key] = value
    with pytest.raises(ValueError, match='provider_reported_direct_semantic_mismatch'):
        _project(case)


def test_duplicate_fields_and_mutated_snapshot_are_rejected():
    case = _case()
    case[3]['direct'].append(deepcopy(case[3]['direct'][0]))
    with pytest.raises(ValueError, match='provider_reported_direct_semantic_mismatch'):
        _project(case)
    security, inputs, snapshots, reference = _case()
    changed = (snapshots[0].model_copy(update=dict(raw_sha256='0'*64)), snapshots[1])
    with pytest.raises(ValueError, match='native_snapshot_binding_mismatch'):
        _project((security, inputs, changed, reference))


def test_legacy_absent_reference_remains_absent():
    assert provider_reported_value_inputs(None, (), security_id='NYSE:SYNTH',
        currency='USD', as_of=PRICE_SESSION) == ()
