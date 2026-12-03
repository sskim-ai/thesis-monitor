"""Canonical exact source admission over synthetic raw owner inputs.

Chart and financial wires use the existing isolated fixture transport. Market
starts at the sealed market-envelope boundary, ahead of the real projector.
These fixtures exercise no physical calls or registration storage.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.canonical_source_inputs import fresh_authority_inputs
from app.services.exact_research_source import exact_scope, selected_identity
from app.services.fresh_financial_stock_owner import assemble_fresh_stock
from app.services.model_execution_plan import compile_model_plan
from app.services.model_timeout_retry import ALL_MODEL_STAGE_ONE_RETRY_V1, roster_model_ceiling
from app.services.research_no_send_run import MarketResearchChild
from app.services.scoped_monitoring_research import prepare_exact_research_source
from app.services.selected_run_lifecycle import SelectedRunLedger
from app.services.selected_source_composition import GRAPH, raw_owner_binding
from app.services.selected_source_context import freeze_exact_child
from app.services.selected_source_preparation import coverage_and_forward
from app.services.selected_source_plan import (
    US_NIGHT_EXCLUDED, SelectedConsumerPolicy, SelectedRequestPlan, excluded_night_receipt,
)
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from scripts.kis_current_fy1_owner import current_fper
from scripts.m12dr_financial_source_authority import build_source_authority
from tests.rev8_source_fixtures import fresh_inputs
from tests.rev10_source_fixtures import wire_clock
from tests.rev28_native_fixtures import native_input
from tests.test_c22ac_selected_whole import binding
from tests.test_exact_research_source import CAPS, NATIVE, admission
from tests.test_kis_no_estimate_owner import inputs as empty_kis_fixture
from tests.test_r2b_r5_market_adapter import fixture as sealed_market_fixture
from tests.test_reported_business_native_projection import window


def _prepared_market(stock, stock_inputs, plan, scope, selected_plan):
    market, ticker, run_id = stock['market'], stock['ticker'], plan.run_id
    packet, _, _ = sealed_market_fixture(market, run=run_id)
    opening = plan.frozen_at
    collected = datetime.fromisoformat(stock['packet']['generated_at'])
    source = packet['market_sources']
    source['cutoff'] = collected.isoformat()
    source['attempt_started_at'] = opening.isoformat()
    component = source['component']
    component['original_source_time'] = (opening + timedelta(seconds=5)).isoformat()
    session = scope['calendar']['target']
    component['session'] = session
    for row in component['value'].get('observations', ()):
        row['observed_at'] = session + 'T00:00:00+00:00'
    component['value_sha256'] = digest(component['value'])
    denials = packet['optional_denials']
    if market == 'us':
        denials['night_futures'] = excluded_night_receipt(run_id)
    publications = dict(contract='fresh-publication-replay-v1', run_id=run_id,
                        providers={}, value_sha256=digest({}))
    versions = {f'class-c/local-{market}.json':sha256_bytes(encoded(stock_inputs['technical_inputs']['local_seed'])+b'\n')}
    seed = binding(market=market, subjects=(ticker,), parent_run_id=run_id, child_id=run_id,
                   execution_purpose=exact.PURPOSE, target_session=session, started_at=opening,
                   request_plan_sha256=selected_plan.plan_sha256, registration_receipt_sha256=digest(scope),
                   attempts={market:source['attempt_id']}, attempt_hashes={market:digest(source)},
                   stock_cohort_hashes={market:digest({ticker:stock})},
                   run_acquisitions=dict(stock=digest(plan.model_dump(mode='json')),
                                         publications=digest(publications),night=digest(None)),
                   class_c_version_set_sha256=digest(versions), optional_denial_set_sha256=digest(denials),
                   night_publication_receipt_sha256=digest(None),
                   raw_owner_bindings={ticker:raw_owner_binding(stock_inputs)},
                   **({'us_night_policy':US_NIGHT_EXCLUDED} if market=='us' else {})).model_dump(mode='json')
    graph = dict(contract=GRAPH, run_seed_sha256=digest(seed), markets={market:deepcopy(source)},
                 class_c=versions, publication_context=publications, optional_denials=denials, night=None,
                 stocks={ticker:build_source_authority(**fresh_authority_inputs(stock, stock_inputs))})
    packet.update(stocks={ticker:stock}, run_seed_sha256=digest(seed), authority_graph_sha256=digest(graph),
                  publication_context=publications, class_c_versions=versions, night_and_publication_context=None)
    return dict(packets={market:packet}, seed=seed, authority_graph=graph, authority_graph_sha256=digest(graph))


def _empty_kis_view(root, ticker, cutoff, kis_plan):
    """Exercise normal empty eligibility without fabricating an estimate."""
    wire = empty_kis_fixture(ticker)
    request = wire['request']
    request.update(plan_sha256=kis_plan['receipt_sha256'],started_at=(cutoff+timedelta(seconds=1)).isoformat())
    receipt = dict(wire['receipt'],request=request,ended_at=(cutoff+timedelta(seconds=2)).isoformat())
    folder = root/'kis'/'estimate'
    folder.mkdir(parents=True)
    (folder/(ticker+'.body')).write_bytes(wire['raw'])
    durable_json(folder/(ticker+'-receipt.json'),receipt,exclusive=True)
    durable_json(folder/(ticker+'-request.json'),request,exclusive=True)
    empty = dict(state='UNAVAILABLE_NO_KIS_RESEARCH_ESTIMATE',value=None)
    rows = [dict(security_code=ticker,eps=empty,provider_per=empty,price=None,action=None,
                 current_fper=current_fper(empty,None,None))]
    return dict(generation_id=kis_plan['generation_id'],rows=rows,rows_sha256=digest(rows))


def admitted_exact_child(tmp_path, market, ticker=None, *, cutoff=None, transport=None):
    """Return the common Source factory tuple, with real Source owners and ledger."""
    ticker = ticker or ('XACT' if market == 'us' else '123456')
    cutoff = cutoff or datetime.now(timezone.utc).replace(microsecond=0)
    scope_override = exact_scope(transport) if transport is not None else None
    if scope_override is not None:
        assert (scope_override.market, scope_override.ticker, scope_override.analysis_as_of) == (market, ticker, cutoff)
    options = {'scope_override':scope_override} if scope_override is not None else {}
    owner, approval, policy, security = admission(market, ticker, cutoff=cutoff, **options)
    _, scope = exact.data(owner, policy=policy)
    generation = scope['generation_id']
    execution = generation + '-analysis'
    ledger = SelectedRunLedger(path=tmp_path/'campaign.jsonl', approval=approval, master_id='fixture-master',
        children={market:dict(generation=generation,subjects=[ticker],execution_generation=execution)},
        provider_caps={}, max_http=0, max_models=roster_model_ceiling([ticker]), database_identity=None,
        staged_markets=True, timeout_retry_market=market, b2_retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,
        wallclock_seconds_max=3600, runtime_cap={'endpoints':{p:[{}] for p in CAPS}}, plan_http_market=market,
        exact_research_owner=owner)
    frozen, compiler, kis_plan, seed = freeze_exact_child(research_owner=owner, policy=policy,
        code_sha='f'*40, native=NATIVE, native_owner_root=tmp_path, config_identities={p:digest(p) for p in CAPS},
        configured_kr_pages=20, listing_rows=[], kis_static_hashes={},
        completed_close_documentation={'path':'static/completed-close-documentation.json','sha256':'a'*64},
        master_id='fixture-master', ohlcv_source_url='https://example.invalid/ohlcv', run_ledger=ledger, enabled=True,
        consumer_policy=SelectedConsumerPolicy(us_night=US_NIGHT_EXCLUDED) if market == 'us' else None)
    selected_plan = SelectedRequestPlan.model_validate(frozen['plan'])
    ledger.bind_source_plan(market, selected_plan, kis_plan=kis_plan)
    plan = compiler['stock']
    with wire_clock(cutoff + timedelta(seconds=4)):
        inputs = fresh_inputs(tmp_path/'wire', ticker, policy=policy, plan=plan, exact_research_owner=owner,
                              financial_scale=1_000_000)
    inputs.update(reported_comparison_business=True,
                  source_window=dict(window(plan), source_query_cutoff=plan.frozen_at.isoformat()),
                  valuation_inputs=native_input(security.model_dump(mode='json'), start=cutoff, run=plan.run_id, policy=policy))
    stock = assemble_fresh_stock(**inputs)
    whole = _prepared_market(stock, inputs, plan, scope, selected_plan)
    kis_view = _empty_kis_view(tmp_path,ticker,cutoff,kis_plan) if market == 'kr' else None
    coverage, forward_views = coverage_and_forward(root=tmp_path,frozen=frozen,whole=whole,kis_plan=kis_plan,
        kis_view=kis_view,collection_seal_sha256=digest(whole))
    _, prepared, cohort = prepare_exact_research_source(research_owner=owner, whole=whole, market=market,
        subjects=(ticker,), generation=plan.run_id, execution_generation=execution, local_seeds={ticker:seed},
        valuation_contexts=coverage['contexts'], coverage=coverage['coverage'], census=coverage['census'],
        forward_views=forward_views or None,enabled=True)
    child = MarketResearchChild(compile_model_plan(cohort, topology='CANONICAL_PRODUCTION', batch_local_dependencies=True),
                                prepared, include_summary=False)
    ledger.source_captured(market)
    ledger.source_owned(child)

    def cleanup():
        child.owner.close()
        exact.close(owner)
        registration.revoke_approval(approval)

    proof = dict(identity=selected_identity(exact.ExactResearchScope.model_validate(scope['scope']),security,scope),
                 research_scope=scope, security=security.model_dump(mode='json'))
    return child, proof, ledger, cleanup
