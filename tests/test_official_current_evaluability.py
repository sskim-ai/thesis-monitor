"""Exercise source-produced current filing ratios through pre-model coverage and B2."""
from copy import deepcopy
from dataclasses import replace

import pytest

from app.services import new_buyer_base_contract as v1
from app.services import new_buyer_v2_contract as contract
from app.services import new_buyer_request_owner as b2
from app.services.new_buyer_input_owner import official_price_diagnostics, qualified_facts
from app.services.historical_valuation_service import append_official_history_candidates
from app.services.kr_forward_valuation_context import KrForwardValuationView
from app.services.unified_snapshot_contract import digest
from tests.rev28_native_fixtures import native_input
from tests.test_c61_economic_judgment import outputs
from tests.test_newbuyer_b2_v2 import inputs
from tests.test_newbuyer_b2_v2_coverage import source, compose, plan_fixture
from tests.test_official_current_multiple_binding import source_view
from tests.test_r9_rev28_native_snapshot import alter


def coverage_fixture(tmp_path, *, metric='PER', market='us', native='denied', history=None):
    kr = market == 'kr'
    ticker = '005930' if kr else 'IBM'
    owner = source(tmp_path / 'stock', ticker=ticker, empty=kr)
    stock = deepcopy(owner.stock)
    quote = stock['packet']['stocks'][0]['current_price_context']
    wire = native_input(owner.security, run=owner.generation, start=plan_fixture.__wrapped__().frozen_at)
    if native == 'denied':
        if kr:
            alter(wire, lambda body: body.update(per='', pbr=''))
        else:
            alter(wire, lambda body: body['metric'].update(peTTM=None, pbQuarterly=None, forwardPE=None))
    elif native == 'sealed':
        wire = dict(contract='provider-native-valuation-unavailable-v1', run_id=owner.generation,
            security_sha256=digest(owner.security), reason='UNAVAILABLE_PROVIDER_REQUEST_NOT_COMPLETED',
            acquisition_binding=digest(['offline', ticker, owner.generation]),
            run_started_at=wire['run_started_at'], cutoff=wire['cutoff'])
        stock['provider_valuation_denial'] = {k: v for k, v in wire.items() if k not in ('run_started_at','cutoff')}
        stock['provider_valuation_denial'].update(started_at=wire['run_started_at'].isoformat(),
                                                cutoff=wire['cutoff'].isoformat())
    fixture = tmp_path / 'filing'
    fixture.mkdir(parents=True)
    view = source_view(fixture, metric=metric, quote=quote, security=owner.security,
                       run_id=owner.generation, native_input=wire, projection=stock['projection'])
    if history is not None:
        view = history(view)
    stock['valuation_view'] = view.model_dump(mode='json')
    stock['packet']['stocks'][0]['current_valuation_view'] = stock['valuation_view']
    stock['packet_sha256'] = digest(stock['packet'])
    stock['input_hashes']['valuation'] = digest(stock['valuation_view'])
    owner = replace(owner, stock=stock)
    coverage = compose(owner)
    current = dict(value=view.price, currency=view.currency, as_of=view.price_session.isoformat(), basis=view.price_basis)
    forward = KrForwardValuationView(native=view, kis=owner.kis_row,
        as_of=owner.kis_plan['as_of'], fresh_plan_sha256=owner.kis_plan['receipt_sha256'],
        source_corpus_sha256=owner.kis_corpus_sha256) if kr else None
    return owner, coverage, view, current, forward


def economic_request(owner, composed, view, quote, forward, *, risk=False, confidence=False, positive=True):
    args = inputs(risk=risk, confidence=confidence, positive=positive, legacy=False)
    first = args['v1_request']
    sub = first['subject']
    ticker = view.ticker
    context = dict(ticker=ticker, valuation_context=composed['contexts'][ticker], current_price=quote,
        r2_valuation=dict(historical_context_only=True, compensating_discount=False,
                          option=dict(archetype='UNRESOLVED', valuation_regime_tier='UNRESOLVED')))
    facts = qualified_facts(context, ticker, owner.generation, valuation_view=view, forward_view=forward)
    sub.update(ticker=ticker, security_id=view.security_id, source_generation_id=owner.generation,
               facts=facts, current_price=quote, economic_context=dict(observations=[], relationships=[]),
               official_price_diagnostics=official_price_diagnostics(owner.stock, dict(current_price=quote)))
    history = append_official_history_candidates(None, view, context)
    if history:
        sub['historical_price_context'] = history
    if confidence:
        from scripts.kis_eps_wire_calibration import sealed
        conf = {k:v for k,v in args['confidence'].items() if k!='receipt_sha256'}
        args['confidence'] = sealed(dict(conf, ticker=ticker, security_id=view.security_id, source_generation=owner.generation))
    first['output_schema'] = v1.output_schema(sub)
    first['request_sha256'] = digest({k:v for k,v in first.items() if k!='request_sha256'})
    coverage, census = composed['coverage'], composed['census']
    args.update(coverage=coverage, census=census, coverage_sha=coverage['receipt_sha256'],
                census_sha=census['receipt_sha256'])
    return b2.build_request(**args), sub


@pytest.mark.parametrize('market,metric,native', [('us','PER','denied'),('us','PBR','denied'),
    ('us','PER','positive'),('us','PER','sealed'),('kr','PER','denied')])
def test_filing_metric_composes_with_exact_native_denials_and_existing_stance_limits(tmp_path, market, metric, native):
    data = coverage_fixture(tmp_path, market=market, metric=metric, native=native)
    owner, composed, view, quote, forward = data
    request, subject = economic_request(*data)
    inp = b2.provider_payload(request, expected_request_sha256=request['request_sha256'])['input']
    ref = f'official-current-valuation:{view.security_id}:{metric}'
    facts = inp['qualified_usable_valuation_facts']
    assert facts[ref]['source_kind'] == 'OFFICIAL_CURRENT_MULTIPLE'
    assert facts[ref]['registry']['unit'] == 'x' and 'provider_snapshot' not in facts[ref]['source_fact']
    assert (len(facts) > 1) == (native == 'positive')
    assert inp['all_metrics_unusable_proof'] is None and inp['economic_price_diagnostics']['arithmetic_count'] == 0
    row = composed['resolutions'][view.ticker]
    assert row['evaluability']['evaluability_state'] == 'EVALUABLE'
    assert {m['metric_ref'] for m in row['metrics'] if m['state']=='USABLE'} == set(facts)
    denied = [b for b in composed['census']['rows'] if b['scope_level']=='METRIC_SCOPED']
    assert all(ref not in b['affected_metric_refs'] for b in denied)
    if native != 'positive':
        assert denied
    assert set(contract.states(inp)) == {'SUPPORTIVE','NEUTRAL','BURDENSOME'}
    out = next(r for r in outputs(request) if r['new_buyer']=='ATTRACTIVE')
    out['valuation_context'].update(business_evidence_refs=['business:p'], valuation_evidence_refs=[ref])
    assert b2.validate_result({'new_buyer_shadow':out}, request,
        expected_request_sha256=request['request_sha256'])['status'] == 'PASS'
    if native == 'denied' and market == 'us' and metric == 'PER':
        for opts, expected in (({'risk':True},'AVOID'), ({'confidence':True},'WAIT'), ({'positive': False},'WAIT')):
            limited, _ = economic_request(*data, **opts)
            assert limited['provider_request']['input']['allowed_stances'] == [expected]
    with pytest.raises(ValueError, match='official_current_quote_binding'):
        qualified_facts(dict(valuation_context=composed['contexts'][view.ticker], current_price=dict(quote,value=1)),
                        view.ticker, view.run_id, valuation_view=view, forward_view=forward)


def test_same_run_official_ref_requires_same_filing_and_price_proof_as_coverage(tmp_path):
    from app.services import new_buyer_v2_policy as policy
    from app.services.provider_valuation_calibration_context import calibration_context
    owner, composed, view, quote, forward = coverage_fixture(tmp_path)
    _, subject = economic_request(owner, composed, view, quote, forward)
    other_quote = deepcopy(owner.stock['packet']['stocks'][0]['current_price_context'])
    other_quote['current_price'] *= 2
    other_root = tmp_path / 'different-close'
    other_root.mkdir()
    other = source_view(other_root, metric='PER', quote=other_quote, security=owner.security,
                        run_id=owner.generation, projection=owner.stock['projection'])
    other_facts = qualified_facts(dict(valuation_context=calibration_context(other)),
                                  view.ticker, view.run_id, valuation_view=other)
    ref = f'official-current-valuation:{view.security_id}:PER'
    assert other_facts[ref]['metadata']['value'] == 2 * subject['facts'][ref]['metadata']['value']
    subject['facts'][ref] = other_facts[ref]
    with pytest.raises(ValueError, match='official_fact_coverage_proof_mismatch'):
        policy.metric_resolution(subject, composed['coverage']['rows'][0], composed['census'])


def test_capture_denial_from_existing_fresh_assembler_is_scoped_to_missing_provider(tmp_path):
    from datetime import timedelta
    from app.services.fresh_financial_stock_owner import assemble_fresh_stock
    from app.services.unified_source_policy import UnifiedSourcePolicy
    from tests.rev8_source_fixtures import fresh_inputs, POLICY
    plan = plan_fixture.__wrapped__()
    policy = UnifiedSourcePolicy(POLICY.allowed_providers | frozenset({'finnhub', 'kiwoom_rest'}))
    raw = fresh_inputs(tmp_path, 'IBM', verified_identity=True, policy=policy, plan=plan)
    security = raw['financial_inputs']['plan']['security']
    raw['valuation_inputs'] = dict(contract='provider-native-valuation-unavailable-v1',
        reason='UNAVAILABLE_PROVIDER_RESPONSE', security_sha256=digest(security), run_id=plan.run_id,
        acquisition_binding=digest(['captured-outcome',plan.run_id]), run_started_at=plan.frozen_at,
        cutoff=plan.frozen_at + timedelta(seconds=8), policy=policy)
    stock = assemble_fresh_stock(**raw)
    template = source(tmp_path / 'template')
    owner = replace(template, generation=plan.run_id, stock=stock, security=security)
    result = compose(owner)
    state = result['resolutions']['IBM']
    assert state['evaluability']['evaluability_state'] == 'ALL_RELEVANT_METRICS_UNUSABLE'
    assert {r['metric'] for r in state['metrics']} == {'PER','PBR'} and state['all_unusable']
    for row in result['census']['rows']:
        assert row['scope_level'] == 'METRIC_SCOPED' and row['reason_codes'] == ['UNAVAILABLE_PROVIDER_RESPONSE']
    stock['provider_valuation_denial']['acquisition_binding'] = 'f' * 64
    with pytest.raises(ValueError, match='sealed_provider_acquisition_denial_binding'):
        compose(owner)
