"""Retain only observed PIT multiples, separately from Kiwoom's undated snapshots."""
from datetime import date, timedelta
import json

from app.services.current_fresh_valuation import CurrentValuationView
from app.services.historical_valuation_service import (
    _own_weekly_history, append_official_history_candidates, attach_retained_history,
    freeze_kr_history, kr_daily_observation, retain_kr_observations,
)
from app.services.security_valuation_basis import unresolved_basis
from app.services.unified_snapshot_contract import digest


def view(day, multiple=10, *, publication='2021-01-02'):
    proof = dict(value=10., qualified=True, quote_basis_comparable=True, simple_multiple=multiple,
                 currency='KRW', method='DART_REPORTED_ANNUAL_BASIC_EPS', period_end=publication,
                 publication_date=publication, evidence_refs=['a'*64], occurrence_ids=['E'], reasons=[],
                 price_basis_evidence=dict(source_sha256=['b'*64]))
    security = dict(canonical_security_id='K1', security_type='common_stock')
    price = dict(currency='KRW',price_basis='close',as_of_date=day)
    inventory = [dict(selected=True,occurrence_id='E',source_sha256='a'*64)]
    methods = dict(PER=proof)
    receipt = unresolved_basis(ticker='TEST', run_id='RUN', security=security, price=price,
                               inventory=inventory, methods=methods)
    return CurrentValuationView(ticker='TEST', security_id='K1', run_id='RUN', currency='KRW',
        price=multiple*10, price_session=day, price_basis='close', price_context_sha256=digest(price),
        security_sha256=digest(security), financial_projection_sha256='c'*64, owner_output_sha256='d'*64,
        metrics=(), security_basis_receipt=receipt, denominator_candidate_inventory=inventory, official_per_share=methods)


def test_regular_delta_frozen_once_and_prior_undated_snapshot_is_not_history(tmp_path):
    session = '2026-11-30'
    older = view('2026-11-26').model_dump(mode='json')
    native = dict(metric='PER', native_snapshot=dict(provider='kiwoom',display_eligible=True,
        security_identity_receipt=dict(status='QUALIFIED_EXACT_SECURITY'), provider_field='per',
        value=13.2, metric_asof=None,retrieval_timestamp='2026-11-26T07:05:00Z',
        raw_sha256='2'*64,source_receipt_sha256='3'*64))
    for d in ['2026-11-26', '2026-11-27', '2026-12-01']:
        pin = retain_kr_observations(tmp_path/('kr-'+d)/'source', d,
                               {'TEST':dict(valuation_view=dict(older,price_session=d,metrics=[native]))})
        terminal = dict(status='RENDER_VERIFIED_NO_SEND', child_binding=dict(assessment_date=d),
                        kr_multiple_observations_sha256=pin)
        (tmp_path/('kr-'+d)/'terminal.json').write_text(json.dumps(terminal))
    (tmp_path/'kr-2026-11-25').mkdir()
    (tmp_path/'kr-2026-11-25'/'kr-multiple-observations.json').write_text('{"sha256":"bad","stocks":{}}')
    root = tmp_path/('kr-'+session)/'source'
    freeze_kr_history(root, session, ['TEST', 'NEW'])
    history = json.loads((root/'financial/TEST/prior-multiple-history.json').read_text())
    assert history['unreadable_sessions'] == 1
    current = attach_retained_history(view(session), history)
    method = current.retained_multiple_history['methods']['PER']
    assert method['status'] == 'INSUFFICIENT'
    assert method['statistics']['deduplicated_observation_count'] == 1
    assert method['statistics']['history_end_date'] == '2026-11-27'
    assert current.retained_multiple_history['provider_snapshot']['PER']['prior'] == {
        'dated_periods':0, 'undated_distinct_raw':1}
    assert json.loads((root/'financial/NEW/prior-multiple-history.json').read_text())['series'] == []
    assert kr_daily_observation(view(session, publication=session).model_dump(mode='json'))['official'] == {}


def test_own_history_rejects_conflicts_different_class_method_and_future_publication():
    current = view('2026-11-30').model_dump(mode='json')
    observed = kr_daily_observation(current)
    sample = dict(observed,session='2026-11-20')
    altered = dict(sample, price=110, official={'PER':dict(sample['official']['PER'], simple_multiple=11)})
    bad = dict(sample, session='2026-11-11', official={'PER':dict(sample['official']['PER'],
                                                                publication_date='2026-11-25')})
    methods = _own_weekly_history([sample, altered, bad, dict(sample,security_id='OTHER'),
            dict(sample,official={'PER':dict(sample['official']['PER'], method='DILUTED')})],
            metric='PER',view=current, proof=current['official_per_share']['PER'])
    assert methods['statistics'] is None and methods['conflicting_days'] == 1


def with_sufficient_official_history(current):
    data = current.model_dump(mode='json')
    proof = data['official_per_share']['PER']
    today = kr_daily_observation(data)
    end = current.price_session - timedelta(days=3)
    rows = []
    for w in range(215):
        session = end - timedelta(weeks=w)
        fiscal_year = session.year - (1 if session.month >= 4 else 2)
        published = date(fiscal_year + 1, 3, 28).isoformat()
        # Each filing was already public at its price date. A new fiscal year
        # changes the denominator independently of the observed price.
        eps = 8 + (fiscal_year - 2020)
        previous = dict(proof, value=float(eps), period_end=f'{fiscal_year}-12-31',
            publication_date=published, simple_multiple=10., evidence_refs=[digest(published)])
        rows.append(dict(today,session=session.isoformat(),price=eps*10.,price_ref=digest(session.isoformat()),
                         official={'PER':previous}))
    stats = _own_weekly_history(rows, metric='PER', view=data, proof=proof)
    assert stats['status'] == 'QUALIFIED'
    return attach_retained_history(current, dict(ticker=current.ticker, session=current.price_session.isoformat(),
        unreadable_sessions=0, series=[dict(security_id=current.security_id, currency=current.currency,
        methods={'PER':{proof['method']:stats}}, provider={})]))


def test_sufficient_official_history_produces_bound_bands_without_provider_ratios():
    current = with_sufficient_official_history(view('2026-11-30'))
    proof = current.official_per_share['PER']
    ctx = dict(ticker='TEST', current_price=dict(value=100.,currency='KRW',as_of='2026-11-30',basis='close'),
               r2_valuation=dict(historical_context_only=True, compensating_discount=False,
                                 option=dict(archetype='MATURE_VALUE_DEFENSIVE', valuation_regime_tier='BASE')))
    assert current.historical_distribution == 'QUALIFIED_METHOD_SPECIFIC_WEEKLY_PIT'
    candidates = append_official_history_candidates(None, current, ctx)['candidates']
    hist = append_official_history_candidates(None, current, ctx)
    assert len(append_official_history_candidates(hist, current, ctx)['candidates']) == 3
    assert len({row['candidate_id'] for row in candidates}) == 3
    assert all(row['low'] == row['high'] == 100 and row['origin'] == 'OFFICIAL_PIT_WEEKLY'
               and row['formula_inputs']['history_ref'] in row['evidence_refs']
               and proof['evidence_refs'][0] in row['evidence_refs'] for row in candidates)
    assert append_official_history_candidates(None,current,dict(ctx,current_price=dict(ctx['current_price'],value=102))) is None


def test_registered_kr_freezes_history_before_source_seal_and_retains_after_owned_valuation(tmp_path, monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace
    from app.services import production_source_backend as backend, prospective_class_c_owner, selected_source_preparation
    from app.services.unified_run_artifacts import durable_json
    from tests.test_c22ab_selected_source import compile_market
    plan = compile_market('kr', '999999')[0]['plan']
    session = '2026-11-30'
    root = tmp_path / ('kr-' + session) / 'source'
    frozen = dict(scope='SELECTED_ORIGINAL_RESEARCH_V1',generation_id=plan.generation_id, sessions={'kr': session},
                  plan=plan.model_dump(mode='json'),shared_run_ledger={},candidate={'financial_plans': {
                      '999999': {'security': {'canonical_security_id': view(session).security_id,
                                              'corp_code': '99999999'}}}})
    durable_json(root/'production-frozen-source-plan.json', frozen)
    ledger=SimpleNamespace(state=lambda:{'plans':{'kr':plan.plan_sha256}},worker_binding=lambda:{},
        identity={'approval_sha256':'a'*64, 'plan_http_market':'kr'},source_captured=lambda m:None,source_owned=lambda c:None)
    fake = SimpleNamespace(verify=lambda:None,plan=SimpleNamespace(validate=lambda:None), owner=SimpleNamespace(close=lambda:None))
    monkeypatch.setattr(prospective_class_c_owner,'require_generation',lambda *a,**kw:None)
    monkeypatch.setattr(backend,'require_captured_phase',lambda *a:None)
    monkeypatch.setattr(backend,'market_inputs',lambda *a:None)
    monkeypatch.setattr(backend,'verify_collection_seal',lambda *a:None)
    def seal(*args, **kwargs):
        assert (root/'financial/999999/prior-multiple-history.json').is_file()
        assert not (root.parent/'kr-multiple-observations.json').exists()
        return {}
    monkeypatch.setattr(backend,'seal_collection',seal)
    stock = dict(valuation_view=dict(view(session).model_dump(mode='json'),ticker='999999'))
    proof = dict(whole=dict(packets={'kr':dict(stocks={'999999':stock})}))
    monkeypatch.setattr(selected_source_preparation,'prepare_child',lambda **kw:(fake,proof))
    class Collector:
        async def collect(self, **kwargs):
            return {}
    asyncio.run(backend.CanonicalProductionSourceBackend.prepare_registered(settings=None,registration_owner=object(),
        run_ledger=ledger,root=root,frozen=frozen,compiler={},credentials={},policy=None,
        deadline=time.monotonic()+600,transport=Collector()))
    assert json.loads((root.parent/'kr-multiple-observations.json').read_text())['999999']['price'] == 100


def test_local_history_reentry_bad_rows_and_optional_write_failure(tmp_path, monkeypatch):
    from app.services import historical_valuation_service as history, unified_run_artifacts
    root = tmp_path/'kr-2026-11-30'/'source'
    day = '2026-11-27'
    stock = view(day).model_dump(mode='json')
    old = tmp_path/('kr-'+day)/'source'
    args = (old, day, {'TEST':{'valuation_view':stock}})
    assert history.retain_kr_observations(*args) == history.retain_kr_observations(*args)
    assert history.retain_kr_observations(old,day,{}) is None
    file = old.parent/'kr-multiple-observations.json'
    payload = json.loads(file.read_text())
    payload['OTHER'] = dict(payload['TEST'],ticker='OTHER',official=['wrong'])
    file.write_text(json.dumps(payload))
    (old.parent/'terminal.json').write_text(json.dumps(dict(status='RENDER_VERIFIED_NO_SEND',
        child_binding=dict(assessment_date=day),kr_multiple_observations_sha256=digest(payload))))
    for _ in range(2):
        freeze_kr_history(root, '2026-11-30', ['OTHER','TEST'])
    lookup = lambda t,s='2026-11-30':history.read_frozen_kr_history(root/'financial'/t,ticker=t,session=s)
    assert lookup('OTHER')['series'] == []
    assert lookup('TEST')['series'][0]['methods']['PER']
    assert lookup('TEST','2026-11-27') is None
    assert history.read_frozen_kr_history(root/'financial/TEST',ticker='OTHER',session='2026-11-30') is None
    file.write_text(json.dumps(dict(payload,TEST={})))
    next_root=tmp_path/'kr-2026-12-01'/'source'
    freeze_kr_history(next_root,'2026-12-01',['TEST'])
    unmatched=history.read_frozen_kr_history(next_root/'financial/TEST',ticker='TEST',session='2026-12-01')
    assert unmatched['series'] == [] and unmatched['unreadable_sessions'] == 1
    def full(*a,**kw):
        raise OSError('optional destination unavailable')
    monkeypatch.setattr(unified_run_artifacts,'durable_json',full)
    assert history.retain_kr_observations(*args) is None
    freeze_kr_history(tmp_path/'kr-2026-12-02'/'source','2026-12-02',['TEST'])
