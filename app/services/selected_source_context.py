"""Freeze one selected child from an existing, current in-memory registration.

The caller seals original protocol documents separately and supplies the native
inspection result. This function opens no database and loads no credentials.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from app.services import prospective_class_c_owner as registration
from app.services import exact_research_admission as exact
from app.services.selected_kis_sources import build_plan as build_kis_plan
from app.services.selected_source_plan import SCOPE, CURRENT_COUNTS, build_stock_plan, compile_selected_plan
from app.services.selected_source_registration import local_seed
from app.services.provider_native_valuation_acquisition import routing_markets
from app.services.unified_snapshot_contract import digest
from app.services.unified_stock_event_input import make_read


def freeze_registered_child(*, registration_owner, **options):
    if options.get('enabled') is True:
        registration._state(registration_owner)
    return _freeze_selected_child(source_owner=registration_owner, **options)


def freeze_exact_child(*, research_owner, **options):
    if options.get('enabled') is True:
        exact.data(research_owner)
    return _freeze_selected_child(source_owner=research_owner, **options)


def _freeze_selected_child(*, source_owner, policy, code_sha, native, native_owner_root,
                            config_identities, configured_kr_pages, listing_rows, kis_static_hashes,
                            completed_close_documentation=None, official_identities=None,
                            consumer_policy=None, master_id=None, ohlcv_source_url=None, enabled=False, run_ledger=None,
                            include_kr_stock_flow=False, kr_stock_chart_v3=False,
                            us_runtime_settings=None, issuer_auxiliary=None, kis_night_settings=None,
                            kis_night_run_root=None, sec_ttm_by_subject=None, enrich_financial_context=False):
    if enabled is not True:
        raise ValueError('selected_source_context_default_off')
    if run_ledger is None:
        raise ValueError('selected_one_campaign_ledger_required')
    document,receipt=exact.source_state(source_owner)
    independent = receipt['purpose'] == exact.PURPOSE
    if independent != (run_ledger.identity.get('purpose') == exact.PURPOSE):
        raise ValueError('exact_research_source_ledger_purpose_mismatch')
    market,generation=receipt['market'],receipt['generation_id']
    if consumer_policy is not None:
        if not master_id or master_id==generation:
            raise ValueError('selected_distinct_master_id_required')
        if market=='us' and (not ohlcv_source_url or not completed_close_documentation):
            raise ValueError('selected_original_market_route_and_close_documentation_required')
    exact.require_source_generation(source_owner,generation,purpose=receipt['purpose'])
    at=datetime.fromisoformat(receipt['cutoff'])
    identities={r['record']['ticker']:r['record']
        for role in document['roles'].values() for r in role['records'] if r['table']=='securitymaster'}
    if set(identities)!=set(receipt['bindings']):
        raise ValueError('selected_current_identity_coverage_required')
    stock=build_stock_plan(market=market,identities=identities,at=at,generation=generation,
        code_sha=code_sha,counts=CURRENT_COUNTS,native=native,registration_sha256=digest(receipt),
        routine_us_no_send_source_seconds=receipt.get('routine_us_no_send_source_seconds'))
    private_local=local_seed(source_owner,stock=stock,policy=policy)
    records=list(identities.values())
    news=[make_read(security=s,market=market,run_id=generation,lookback_days=3,security_records=records) for s in records]
    compiler=dict(stock=stock,identities=identities,news_reads=news,config_identities=config_identities,
        configured_kr_pages=configured_kr_pages,kr_post_acquisition_completeness_approved=True,
        exact_financial_owner=True,valuation_market_types=routing_markets(identities,listing_rows=listing_rows),
        transient_retry_max=0)
    if independent:
        compiler['exact_research'] = True
    if sec_ttm_by_subject is not None:
        # Freeze the caller's finite accession scope through the existing
        # compiler and admission hashes; discovery never expands this map.
        compiler['sec_ttm_by_subject'] = sec_ttm_by_subject
    # Only the existing plan-derived, unbounded-policy production path expands
    # its finite optional slots. Keep explicit trial HTTP caps unchanged.
    enrichment = (enrich_financial_context and run_ledger.identity.get('plan_http_market') == market
                  and (not independent or run_ledger.identity['exact_research_limits']['max_http'] is None))
    if enrichment and market == 'us':
        compiler['sec_archive_auto'] = True
    if enrichment and market == 'us' and sec_ttm_by_subject is None:
        compiler['sec_ttm_auto'] = True
    if market == 'kr' and run_ledger.identity.get('plan_http_market') == 'kr':
        compiler['dart_business_report'] = True
        if enrichment:
            compiler['dart_capital_disclosures'] = True
    if include_kr_stock_flow is not False:
        compiler['include_kr_stock_flow'] = include_kr_stock_flow
    if kis_night_settings is not None:
        from app.services.regular_kis_night import make_regular_night_plan
        from app.services.selected_source_plan import KIS_NIGHT_REST, SelectedConsumerPolicy
        if run_ledger.identity.get('plan_http_market') != market:
            raise ValueError('regular_kis_night_plan_derived_scope_required')
        compiler['kis_night_rest'] = make_regular_night_plan(
            at, settings=kis_night_settings, kr_run_root=kis_night_run_root)
        consumer_policy = SelectedConsumerPolicy(us_night=KIS_NIGHT_REST)
    if consumer_policy is not None:
        compiler['selected_consumer_policy']=consumer_policy
    if market=='us' and 'SKHY' in identities:
        if not issuer_auxiliary or set(issuer_auxiliary)!={'security','official_identity_sha256'}:
            raise ValueError('PLAN_INCOMPLETE:us:issuer_auxiliary')
        compiler.update(auxiliary_security=issuer_auxiliary['security'],
            auxiliary_identity_sha256=issuer_auxiliary['official_identity_sha256'])
    elif issuer_auxiliary is not None:
        raise ValueError('selected_auxiliary_issuer_scope_denied')
    kis=build_kis_plan(generation=generation,as_of=at.isoformat(),
        securities={t:dict(s,currency='KRW') for t,s in identities.items()},static_hashes=kis_static_hashes,
        **(dict(plan_derived_http=True) if run_ledger and run_ledger.identity.get('plan_http_market') == 'kr' else {})
        ) if market=='kr' else None
    compiled=compile_selected_plan(compiler_args=compiler,kis_plan=kis)
    target=next(iter({r.latest_completed_session for r in stock.reads}))
    symbols=compiled['candidate']['us_market_symbols']
    frozen=dict(**{k:v for k,v in compiled.items() if k!='plan'},scope=SCOPE,selected_market=market,
        execution_purpose=receipt['purpose'],generation_id=generation,frozen_at=at.isoformat(),
        plan=compiled['plan'].model_dump(mode='json'),stock_plan=stock.model_dump(mode='json'),
        security_records=records,native_owner=native,native_owner_root=str(native_owner_root),
        us_market_symbols=symbols,us_market_reads=[dict(role='us_market:'+s,symbol=s,market='us',
            provider='ohlcv_analyst',response_provider='kiwoom',period='daily',adjusted=True,
            session_date=target,max_requests=1,params=dict(symbol=s,market='US',periods='daily',count=2,
                include_indicators='false',indicator_limit=0,adjusted='true')) for s in symbols],
        sessions={market:target},query_kst_date=at.astimezone(ZoneInfo('Asia/Seoul')).date().isoformat(),
        kr_local_cap=min(configured_kr_pages,20),config_identities=config_identities,
        completed_close_documentation=completed_close_documentation,
        valuation_official_identities=official_identities or {},registration_receipt_sha256=digest(receipt),
        private_class_c_storage='MEMORY_ONLY',financial_use_granted=False)
    from app.services.provider_native_technical import DEPENDENCY_SCOPE
    frozen['native_dependency_scope'] = DEPENDENCY_SCOPE
    if kr_stock_chart_v3 is not False:
        if kr_stock_chart_v3 is not True or market != 'kr':
            raise ValueError('kr_stock_chart_v3_scope')
        frozen['kr_stock_chart_v3'] = True
    if master_id is not None:frozen['master_id']=master_id
    if receipt.get('execution') is not None:frozen['execution_event']=receipt['execution']
    if us_runtime_settings is not None:
        from app.config import Settings
        if market!='us' or not isinstance(us_runtime_settings, Settings):
            raise ValueError('us_sr_effective_settings_required')
        frozen['us_selected_dated_sr'] = dict(generation=generation, session=target,
            enabled=us_runtime_settings.us_price_structure_v3_enabled)
    if ohlcv_source_url is not None:frozen['ohlcv_source_url']=ohlcv_source_url
    if run_ledger is not None:
        child=(run_ledger.selected_child(market) if run_ledger.identity.get('staged_markets')
               else run_ledger.identity['children'][market])
        if child['generation']!=generation or tuple(child['subjects'])!=stock.subjects:
            raise ValueError('selected_shared_budget_child_scope_changed')
        optional_news = run_ledger.identity.get('runtime_cap', {}).get('optional_news_429')
        if optional_news is not None:
            from app.services.campaign_runtime_cap import OPTIONAL_NEWS_429
            if market != 'us' or optional_news != OPTIONAL_NEWS_429:
                raise ValueError('selected_optional_news_policy_scope_mismatch')
            frozen['optional_news_429'] = optional_news
        frozen['shared_run_ledger']=run_ledger.worker_binding()
    return frozen,compiler,kis,private_local
