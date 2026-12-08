"""Real projector/selected-owner regression at the market-local 160/161 boundary.

Provider wires are synthetic and use existing MockTransport fixtures. These
tests neither resume a retained Source nor collect live financial/model data.
"""
from copy import deepcopy
from datetime import datetime
import socket

import pytest

from app.services.bounded_financial_projection import project
from app.services.bounded_financial_stock_owner import reported_comparisons
from app.services.canonical_business_quality_owner import derive_fresh
from app.services.reported_financial_limitation import REASON, bound_quality, issue, verified
from app.services.selected_financial_owner import select, validate
from app.services.unified_snapshot_contract import digest
from app.services.unified_stock_acquisition import ROLES, UNIVERSE, make_reads
from tests.rev8_source_fixtures import fresh_inputs
from tests.test_unified_stock_acquisition import plan as stock_plan_fixture


def dated_plan(instant, generation='synthetic-stale-boundary'):
    at = datetime.fromisoformat(instant)
    universe = {market: {'eligible_subjects': list(tickers)} for market, tickers in UNIVERSE.items()}
    identities = {ticker: {'canonical_security_id': 'security-' + ticker,
        'exchange': 'NASDAQ' if market == 'us' else 'KRX'}
        for market, tickers in UNIVERSE.items() for ticker in tickers}
    counts = {market: {role: 300 for role in ROLES} for market in UNIVERSE}
    return stock_plan_fixture.__wrapped__().model_copy(update=dict(
        run_id=generation, frozen_at=at, reads=make_reads(universe, identities, at=at, counts=counts)))


def financial_fixture(root, ticker, instant, **kwargs):
    return fresh_inputs(root, ticker, verified_identity=True,
        plan=dated_plan(instant), **kwargs)['financial_inputs']


def selected_quality(inputs, projection):
    plan = inputs['plan']
    facts, _ = reported_comparisons(plan, projection)
    owner = select(plan=plan, acquisition=inputs['acquisition'], projection=projection, facts=facts)
    validate(owner, projection=projection, facts=facts, bridge=None)
    quality = derive_fresh(projection=projection, facts=facts, ticker=plan['ticker'],
        security_id=plan['security']['canonical_security_id'], run_id=plan['run_id'])
    return facts, quality


@pytest.fixture(autouse=True)
def no_live_connections(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('offline_stale_fixture_attempted_live_connection')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket.socket, 'connect_ex', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)


@pytest.mark.parametrize('ticker,before,after', [
    ('MU', '2026-12-08T04:59:59+00:00', '2026-12-08T05:00:00+00:00'),
    ('IBM', '2026-12-08T04:59:59+00:00', '2026-12-08T05:00:00+00:00'),
    ('WRD', '2026-12-08T04:59:59+00:00', '2026-12-08T05:00:00+00:00'),
    ('005930', '2026-12-07T14:59:59+00:00', '2026-12-07T15:00:00+00:00'),
])
def test_market_local_boundary_preserves_originals_and_denies_current_use(tmp_path, ticker, before, after):
    current_inputs = financial_fixture(tmp_path / 'current', ticker, before)
    current = project(**current_inputs)
    facts, quality = selected_quality(current_inputs, current)
    assert current['freshness']['full_financial_freshness'] == 'current'
    assert current['fields'] and current['context_eligible'] and facts
    assert quality['receipt']['state'] == 'verified_usable'
    assert 'financial_staleness' not in current and 'stale_reported_diagnostics' not in current

    inputs = financial_fixture(tmp_path / 'stale', ticker, after)
    original_receipts = digest(inputs['receipts'])
    original_bodies = {p.name: p.read_bytes() for p in inputs['directory'].iterdir() if p.is_file()}
    stale = project(**inputs)
    facts, quality = selected_quality(inputs, stale)
    limitation = bound_quality(stale, quality)
    assert limitation['age_days'] == 161 and limitation['cadence_days'] == 160
    assert stale['freshness']['full_financial_freshness'] == 'stale'
    assert stale['fields'] == stale['comparisons'] == stale['comparison_candidates'] == []
    assert stale['quality_bundles'] == facts == []
    assert not stale['context_eligible'] and not stale['direction_eligible']
    assert not limitation['numerical_context_allowed'] and not limitation['valuation_denominator_allowed']
    assert quality['receipt']['state'] == 'not_applicable' and quality['fact'] is None
    assert stale['snapshots']
    diagnostics = stale['stale_reported_diagnostics']
    assert diagnostics['field_count'] > 0 and diagnostics['field_count'] == len(diagnostics['field_quality'])
    assert all('value' not in row for row in diagnostics['field_quality'])
    assert [d for d in stale['denials'] if d['reason'] != REASON] == current['denials']
    assert digest(inputs['receipts']) == original_receipts
    assert all((inputs['directory'] / name).read_bytes() == raw for name, raw in original_bodies.items())


@pytest.fixture
def stale_projection(tmp_path):
    inputs = financial_fixture(tmp_path, '005930', '2026-12-07T15:00:00+00:00')
    return inputs, project(**inputs)


@pytest.mark.parametrize('reason', [
    'HTTP_FAILURE', 'LATEST_SELECTED_PERIOD_UNAVAILABLE_NO_OLDER_SUBSTITUTION',
    'LINEAGE_OR_COMPATIBLE_TUPLE_MISMATCH', 'AMBIGUOUS_CURRENT_OCCURRENCE',
    'AMBIGUOUS_PRIOR_OCCURRENCE',
])
def test_other_source_and_integrity_denials_are_not_reclassified(stale_projection, reason):
    inputs, projection = stale_projection
    changed = deepcopy(projection)
    changed['denials'].append({'field': 'all', 'reason': reason})
    assert issue(changed, market='kr', cutoff=inputs['plan']['cutoff'], cadence_days=160) is None
    with pytest.raises(ValueError, match='stale_financial_limitation_changed'):
        verified(changed)


@pytest.mark.parametrize('failure', ['unknown_field', 'source_scope', 'bad_lineage', 'missing_diagnostics'])
def test_comparison_diagnostic_needs_verified_field_scope(stale_projection, failure):
    inputs, projection = stale_projection
    changed = deepcopy(projection)
    if failure == 'unknown_field':
        changed['denials'].append({'field': 'unknown_metric', 'reason': 'PERIOD_NOT_COMPARABLE'})
    elif failure == 'source_scope':
        changed['denials'].append({'field': 'all', 'reason': 'PERIOD_NOT_COMPARABLE'})
    elif failure == 'bad_lineage':
        changed['stale_reported_diagnostics']['field_quality'][0]['quality_errors'] = ['LINEAGE_UNRESOLVED']
    else:
        changed.pop('stale_reported_diagnostics')
    assert issue(changed, market='kr', cutoff=inputs['plan']['cutoff'], cadence_days=160) is None


def test_selected_owner_replays_originals_instead_of_accepting_a_resealed_projection(stale_projection):
    inputs, projection = stale_projection
    changed = deepcopy(projection)
    changed['stale_reported_diagnostics']['fields_sha256'] = 'a' * 64
    changed['financial_staleness'] = issue(changed, market='kr', cutoff=inputs['plan']['cutoff'], cadence_days=160)
    assert changed['financial_staleness'] is not None
    with pytest.raises(ValueError):
        select(plan=inputs['plan'], acquisition=inputs['acquisition'], projection=changed, facts=[])


def test_stale_does_not_grant_an_issuer_bridge(stale_projection):
    inputs, projection = stale_projection
    plan = inputs['plan']
    with pytest.raises(ValueError, match='EXPECTED_BUSINESS_QUALITY_OWNER_OUTPUT_MISSING'):
        derive_fresh(projection=projection, facts=[], ticker=plan['ticker'],
            security_id=plan['security']['canonical_security_id'], run_id=plan['run_id'], bridge={'unqualified': True})


@pytest.mark.parametrize('market,ticker,instant', [
    ('us', 'XACT', '2026-12-08T05:00:00+00:00'),
    ('kr', '123456', '2026-12-07T15:00:00+00:00'),
])
def test_independent_research_uses_same_stale_owner_without_registration(tmp_path, monkeypatch, market, ticker, instant):
    from app.services import exact_research_admission as exact
    from app.services import prospective_class_c_owner as registration
    from app.services.fresh_financial_stock_owner import assemble_fresh_stock
    from app.services.selected_source_plan import COUNTS, build_stock_plan
    from tests.rev28_native_fixtures import native_input
    from tests.test_exact_research_source import NATIVE, admission

    cutoff = datetime.fromisoformat(instant)
    monkeypatch.setattr(registration, '_now', lambda: cutoff)
    owner, approval, policy, security = admission(market, ticker, cutoff=cutoff)
    try:
        seed, receipt = exact.data(owner, policy=policy)
        plan = build_stock_plan(market=market, identities={ticker: security.model_dump(mode='json')},
            at=cutoff, generation=receipt['generation_id'], code_sha='f' * 40, counts=COUNTS,
            native=NATIVE, registration_sha256=digest(receipt))
        inputs = fresh_inputs(tmp_path / 'independent', ticker, policy=policy, plan=plan,
            exact_research_owner=owner)
        inputs['valuation_inputs'] = native_input(security.model_dump(mode='json'),
            start=cutoff, run=plan.run_id, policy=policy)
        stock = assemble_fresh_stock(**inputs)
        assert stock['status'] == 'PASS'
        assert stock['financial_state']['status'] == 'STALE_REPORTED_FINANCIAL_LIMITATION'
        assert bound_quality(stock['projection'], stock['quality_view'])['age_days'] == 161
        assert set(seed['roles']) == {'security_identity'}
        row, = stock['packet']['stocks']
        assert row['thesis'] == {} and row['thesis_version'] is None
        assert stock['input_hashes']['local'] == digest(seed)
        # This is Source preparation only; no research admission or B/B2
        # permission is inferred from a denial-only financial receipt.
    finally:
        exact.close(owner)
        registration.revoke_approval(approval)
