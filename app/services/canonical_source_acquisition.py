"""Opt-in all-source acquisition. No model, delivery, production write or fallback."""
import base64
from datetime import datetime, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from pydantic import TypeAdapter
from sqlmodel import Session, create_engine

from app.macro.providers.base import MacroProviderResult
from app.macro.providers.market import OhlcvMarketProvider
from app.models.security import SecurityMaster
from app.providers.kiwoom_rest_client import KiwoomRestClient
from app.services.bounded_financial_acquisition import collect, SystemicStop
from app.services.fresh_publication_replay import PROVIDERS, public_request
from app.services.kiwoom_kr_market_context_service import KiwoomKrMarketContextService
from app.services.sealed_financial_reader import SealedFinancialReader
from app.services.sealed_fresh_dispatch import consume_bound_result
from app.services.sealed_native_bridge import SealedNativeBridge
from app.services.sealed_source_transport import SealedSourceTransport
from app.services.unified_event_acquisition import EventAcquisition
from app.services.unified_kiwoom_observer import KiwoomRead, KiwoomReceiptObserver
from app.services.unified_live_source_transport import SourceSafetyStop
from app.services.research_artifact_budget import ArtifactCapacityError
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_source_observer import OhlcvRead, OhlcvReceiptObserver
from app.services.unified_stock_event_input import NewsRead, PlannedNewsTransport, PROVIDERS as NEWS_PROVIDERS


def now():
    return datetime.now(timezone.utc)


def event_target(session, records, read, *, exact_research=False):
    target = None
    for raw in records:
        row = SecurityMaster.model_validate(raw)
        session.add(row)
        if exact_research and read.security['id'] is None and raw == read.security:
            if target is not None:
                raise ValueError('event_exact_identity_ambiguous')
            target = row
    session.commit()
    if target is None and read.security['id'] is not None:
        target = session.get(SecurityMaster, read.security['id'])
    if target is None or target.id is None or target.ticker != read.subject:
        raise ValueError('event_clean_persisted_identity_required')
    return target


class PublicationCapture(httpx.AsyncBaseTransport):
    def __init__(self, sealed, name, run_id, root):
        self.sealed, self.name, self.run_id, self.root = sealed, name, run_id, root
        self.receipts = []
        self.received_at = None

    async def handle_async_request(self, request):
        before = set(self.sealed.dispatcher.results)
        response = await self.sealed.handle_async_request(request)
        new = set(self.sealed.dispatcher.results) - before
        if len(new) != 1:
            raise SourceSafetyStop('publication_exact_dispatch_receipt_required')
        key = new.pop()
        final = self.sealed.dispatcher.results[key]
        last = final['attempts'][-1]
        self.received_at = datetime.fromisoformat(last['finished_at'])
        d = next(d for d in self.sealed.dispatcher.plan.descriptors if d.logical_request_id == key)
        row = dict(run_id=self.run_id, provider=self.name, artifact=d.raw_path if final['status'] == 'PASS' else last.get('artifact'),
            artifact_sha256=sha256_bytes(response.content), requested_at=last['started_at'],
            received_at=last['finished_at'], outcome='HTTP_RESPONSE', http_status=response.status_code,
            request=public_request(request), sealed_logical_id=key, sealed_final_receipt_sha256=final['receipt_sha256'])
        self.receipts.append(row)
        durable_json(self.root / f'receipt-{len(self.receipts):03d}.json', row, exclusive=True)
        return response


async def acquire_all(*, root, frozen, settings, dispatcher, inner, policy, guard, test_worker=None, retained_sec=None,
                      native_settings=None, regular_night_cutoff=None, regular_night_worker_reserve=0):
    from app.services.test_only_native_runtime import NativeWorkerTestCapability
    try:
        return await _acquire_all(root=root, frozen=frozen, settings=settings, dispatcher=dispatcher,
            inner=inner, policy=policy, guard=guard, test_worker=test_worker, retained_sec=retained_sec,
            native_settings=native_settings, regular_night_cutoff=regular_night_cutoff,
            regular_night_worker_reserve=regular_night_worker_reserve)
    finally:
        if type(test_worker) is NativeWorkerTestCapability:
            test_worker.revoke()


async def _acquire_all(*, root, frozen, settings, dispatcher, inner, policy, guard, test_worker=None, retained_sec=None,
                       native_settings=None, regular_night_cutoff=None, regular_night_worker_reserve=0):
    """Freeze, then enter once; every HTTP attempt belongs to the one dispatcher."""
    guard()
    from app.services.test_only_native_runtime import is_test_scope, native_test_input
    test_scope = is_test_scope(frozen, plan_generation=dispatcher.plan.generation_id)
    if test_scope != (test_worker is not None):
        raise SourceSafetyStop('native_test_scope_capability_required')
    if (frozen.get('generation_id') != dispatcher.plan.generation_id
            or frozen.get('stock_plan', {}).get('run_id') != dispatcher.plan.generation_id):
        raise SourceSafetyStop('native_acquisition_generation_mismatch')
    from app.services.market_delta_acquisition import require_market_delta
    selected_phases = require_market_delta(frozen, dispatcher.plan)
    from app.services.selected_source_plan import SCOPE, decode_stock_plan
    selected = frozen.get('scope') == SCOPE
    kr_only = frozen.get('scope') == 'KR8_ONLY' or selected and frozen.get('selected_market') == 'kr'
    us_only = frozen.get('scope') == 'US14_ONLY' or selected and frozen.get('selected_market') == 'us'
    if native_settings is not None and (not selected or test_scope or native_settings is not settings):
        raise SourceSafetyStop('native_local_settings_scope_mismatch')
    if selected:
        from app.services.selected_source_plan import SelectedRequestPlan
        if (type(dispatcher.plan) is not SelectedRequestPlan
                or dispatcher.plan.market != frozen.get('selected_market')
                or decode_stock_plan(frozen).planning_only):
            raise SourceSafetyStop('selected_current_dispatch_plan_required')
    regular_night = selected and dispatcher.plan.kis_night_rest is not None
    if regular_night != (regular_night_cutoff is not None):
        raise SourceSafetyStop('selected_regular_night_deadline_required')
    skipped_news = {}
    if us_only and selected:
        from app.services.selected_news_rate_limit import skipped_slots
        skipped_news = skipped_slots(frozen, dispatcher.plan)
        if frozen.get('optional_news_429') != dispatcher.run_ledger.identity.get('runtime_cap', {}).get('optional_news_429'):
            raise SourceSafetyStop('optional_news_frozen_campaign_policy_mismatch')
        from app.services.selected_source_plan import us_night_optional
        optional_night = us_night_optional(frozen)
        if optional_night != (dispatcher.run_ledger.identity.get('runtime_cap', {}).get('optional_night')
                == 'SELECTED_US_OPTIONAL_NIGHT_V1'):
            raise SourceSafetyStop('optional_night_frozen_campaign_policy_mismatch')
    if kr_only and not selected:
        from scripts.kr8_source_scope import require_kr8_plan
        require_kr8_plan(frozen)
    if frozen.get('scope') == 'US14_ONLY':
        from scripts.us14_source_scope import require_us14_plan
        require_us14_plan(frozen)
    from app.services.completed_price_state import require_plan
    from app.services.sealed_completed_price import collect_one, documentation
    close_slots = () if selected_phases is not None else require_plan(dispatcher.plan, decode_stock_plan(frozen))
    if close_slots:
        documentation(root, frozen)
    sealed = SealedSourceTransport(dispatcher, inner, providers={d.provider for d in dispatcher.plan.descriptors})
    if test_scope:
        native_payload = native_test_input(capability=test_worker, root=root, frozen=frozen,
            settings=settings, transport=sealed)
    else:
        native_payload = {**{k: frozen[k] for k in ('native_owner', 'stock_plan', 'us_market_symbols')},
            'latest_completed_us_session': frozen['sessions'].get('us')}
    from app.services.kr_stock_flow_source import require_planned_reads
    try:
        planned = require_planned_reads(decode_stock_plan(frozen), dispatcher.plan,
                                       frozen.get('kr_stock_flow_reads'))
    except ValueError as exc:
        raise SourceSafetyStop(str(exc)) from exc
    if planned:
        native_payload['kr_stock_flow_reads'] = planned
    durable_json(root / 'live-dispatch-once.json', {'started_at': now().isoformat(),
        'plan_sha256': dispatcher.plan.plan_sha256}, exclusive=True)
    native_input = root / 'native-input.json'
    durable_json(native_input, native_payload, exclusive=True)
    bridge = SealedNativeBridge(owner_root=Path(frozen['native_owner_root']), input_path=native_input,
        input_sha256=sha256_bytes(native_input.read_bytes()), output=root/'native', transport=sealed,
        market_reads=frozen['us_market_reads'], test_worker=test_worker,
        settings=native_settings if native_settings is not None else (settings if selected and us_only and not test_scope
            and getattr(dispatcher.plan, 'routine_us_no_send_source_seconds', None) is not None else None))
    result = {}
    from app.services.kis_night_collection import KisNightCustodyError, record_kis_night_custody_failure

    async def phase(name, action):
        if selected_phases is not None and name not in selected_phases:
            result[name] = {'status': 'NOT_RUN_OUTSIDE_MARKET_DELTA'}
            durable_json(root / ('phase-' + name + '.json'), result[name], exclusive=True)
            return
        guard()
        before = set(dispatcher.results)
        try:
            value = await action()
            result[name] = {'status': 'CAPTURED_NOT_QUALIFIED', 'value': value}
        except (SourceSafetyStop, SystemicStop):
            raise
        except KisNightCustodyError as exc:
            result[name] = {'status': 'FAILED_LOCAL_CUSTODY', 'custody': exc.receipt}
            record_kis_night_custody_failure(root/'kis-night-custody-failure.json', exc)
            raise
        except (OSError, ArtifactCapacityError):
            # Local storage failures are not captured provider unavailability.
            raise
        except Exception as exc:
            # Never archive exception strings that may contain request credentials.
            result[name] = {'status': 'FAILED', 'error_class': type(exc).__name__}
            from app.services.optional_night_source import error_location
            result[name]['error_location'] = error_location(exc)
            result[name]['failure_provenance'] = dict(
                phase=name, generation_id=frozen['generation_id'], plan_sha256=dispatcher.plan.plan_sha256,
                failed_receipts={key: dispatcher.results[key]['receipt_sha256']
                    for key in sorted(set(dispatcher.results) - before)
                    if dispatcher.results[key]['status'] == 'FAILED'})
        durable_json(root / ('phase-' + name + '.json'), result[name], exclusive=True)
        print(json.dumps({'phase': name, 'status': result[name]['status']}), flush=True)

    async def us_market():
        await bridge.command({'discovery': True})
        observer = OhlcvReceiptObserver(root=root/'markets/us', run_id=frozen['generation_id'],
            attempt_id=frozen['generation_id']+':us:A1', reads=tuple(OhlcvRead.model_validate(r) for r in frozen['us_market_reads']), policy=policy)
        provider = OhlcvMarketProvider(transport=bridge, source_observer=observer)
        provider.settings = settings
        at = now()
        durable_json(root/'markets/us-query.json', {'observed_at': at.isoformat()}, exclusive=True)
        return TypeAdapter(MacroProviderResult).dump_python(await provider.collect(at), mode='json')

    async def kr_market():
        reads = tuple(KiwoomRead.model_validate(r) for r in frozen['candidate']['kr_market_reads'])
        observer = KiwoomReceiptObserver(root=root/'markets/kr', run_id=frozen['generation_id'],
            attempt_id=frozen['generation_id']+':kr:A1', session_date=datetime.fromisoformat(frozen['sessions']['kr']).date(),
            reads=reads, policy=policy, completed_session_only=True)
        client = KiwoomRestClient(app_key=settings.kiwoom_app_key, secret_key=settings.kiwoom_secret_key,
            base_url=settings.kiwoom_rest_base_url, timeout_seconds=600, max_retries=0,
            request_interval_seconds=settings.kiwoom_rest_request_interval_seconds, transport=sealed, source_observer=observer)
        at = now()
        durable_json(root/'markets/kr-query.json', {'observed_at': at.isoformat()}, exclusive=True)
        try:
            service=KiwoomKrMarketContextService
            options={}
            if selected and frozen['candidate'].get('consumer_policy'):
                from app.services.selected_market_collection import SelectedKrMarketCollection
                service=SelectedKrMarketCollection
                options['consumer_policy']=frozen['candidate']['consumer_policy']
            value = await service(client, max_pages=frozen['kr_local_cap'],
                completed_session_only=True,**options).collect(session_date=observer.session_date, observed_at=at)
        except (SourceSafetyStop, SystemicStop):
            raise
        except Exception:
            # Preserve the failed owner's receipt. Independent frozen reads may
            # still be collected, but cannot retroactively qualify that owner.
            client.source_observer = None
            for read in reads:
                key = 'kr_market:'+read.key
                if key in dispatcher.results:
                    continue
                cursor = ''
                for page in range(1, read.max_pages+1):
                    try:
                        response = await client.request(endpoint=read.endpoint, api_id=read.api_id, body=read.body,
                            continuation=page>1, next_key=cursor)
                        if not response.continuation:
                            break
                        cursor = response.next_key
                    except (SourceSafetyStop, SystemicStop):
                        raise
                    except Exception:
                        break
            raise
        return dict(cross_section=value.cross_section.model_dump(mode='json'), audit=value.audit.model_dump(mode='json'))

    async def financial(ticker, plan):
        path = root/'financial'/ticker
        reader = SealedFinancialReader(plan, path, dispatcher=dispatcher, transport=sealed.inner, guard=guard,
            retained_sec=(retained_sec or {}).get(ticker),
            api_key=settings.opendart_api_key if plan['market'] == 'kr' else None,
            user_agent=settings.sec_user_agent if plan['market'] == 'us' else None)
        try:
            value = await collect(reader)
            store = getattr(dispatcher, 'dart_report_store', None)
            report = value.get('dart_report', {})
            if store is not None and report.get('status') in {'CAPTURED', 'RETAINED'}:
                from app.services.bounded_financial_projection import _raw
                from app.services.retained_dart_annual import retain_prior_annual

                rows = [item for receipt in reader.receipts if receipt['stage']=='discovery'
                        and not receipt.get('failure_class') for item in
                        json.loads(_raw(path, receipt['artifact'], reader.receipts)).get('list', ())]
                retain_prior_annual(store, plan, report['filing'], rows, path, value)
        finally:
            durable_json(path/'owner-receipts.json', reader.receipts, exclusive=True)
            durable_json(path/'owner-acquisition.json', reader.output_state, exclusive=True)
        return value

    async def publication(name):
        capture = PublicationCapture(sealed, name, frozen['generation_id'], root/'publications'/name)
        options = ({'daily_fx': frozen['candidate']['macro_queries']['ecos'].get('daily_fx', ())}
                   if name == 'ecos' else {})
        provider = PROVIDERS[name](transport=capture, clock=lambda: capture.received_at, **options)
        provider.settings = settings
        value = await provider.collect(datetime.fromisoformat(frozen['frozen_at']))
        return TypeAdapter(MacroProviderResult).dump_python(value, mode='json')

    async def night_value():
        from app.jobs.probe_krx_night_futures import fetch_live_probe, KRX_FUTURES_DAILY_URL, USER_AGENT
        from app.macro.providers.krx import materialize_night_probe
        from app.services.krx_night_history_service import persist_krx_response
        capture = PublicationCapture(sealed, 'krx_night_futures', frozen['generation_id'], root/'night/probe')
        at = datetime.fromisoformat(frozen['frozen_at'])
        if now().astimezone(ZoneInfo('Asia/Seoul')).date().isoformat() != frozen['query_kst_date']:
            raise SourceSafetyStop('night_query_day_drift_requires_new_generation')
        probe = await fetch_live_probe(run_date=at.astimezone(ZoneInfo('Asia/Seoul')).date(), observation_time=at,
            api_key=settings.krx_open_api_key, transport=capture, max_lookback_days=7,
            hard_stop_on_error=us_only and selected and optional_night)
        probe.live_source = True
        days = {r['request']['params']['basDd'] for r in capture.receipts}
        earliest = min(days)
        history = PublicationCapture(sealed, 'krx_night_futures', frozen['generation_id'], root/'night/history')
        async with httpx.AsyncClient(transport=history, headers={'AUTH_KEY': settings.krx_open_api_key,
                'User-Agent': USER_AGENT}, timeout=600) as client:
            for day in frozen['candidate']['night_query_dates']:
                if selected and frozen['candidate'].get('consumer_policy'):
                    break  # Original current probe only; no redundant chart-history backfill.
                if day.replace('-', '') >= earliest:
                    continue
                response = await client.get(KRX_FUTURES_DAILY_URL, params={'basDd': day.replace('-', '')})
                if response.status_code == 200:
                    persist_krx_response(root=root/'night/native-history', query_date=datetime.fromisoformat(day).date(),
                        fetched_at=history.received_at, http_status=200, raw_body=response.content)
        value = TypeAdapter(MacroProviderResult).dump_python(materialize_night_probe(
            probe, history_directory=root/'night/native-history', night_end_dates=True), mode='json')
        durable_json(root/'night/query.json', {'observed_at': at.isoformat()}, exclusive=True)
        return value

    async def night():
        from app.services.selected_source_plan import us_night_optional
        from app.services.optional_night_source import collect_optional
        if not us_night_optional(frozen):
            return await night_value()
        return await collect_optional(night_value, frozen=frozen, results=dispatcher.results,
            run_ledger=dispatcher.run_ledger)

    async def news(read):
        read = NewsRead.model_validate(read)
        if read.subject in skipped_news:
            return skipped_news[read.subject]
        from app.services.selected_news_rate_limit import current_rows
        limited = current_rows(root, frozen, dispatcher.plan, dispatcher.results)
        if read.subject in limited:
            key = 'events:' + read.subject
            if key in dispatcher.used:
                raise SourceSafetyStop('optional_news_repeated_logical_request')
            dispatcher.used.add(key)
            return limited[read.subject]
        path = root/'events'/read.subject
        transport = PlannedNewsTransport(read=read, root=path, policy=policy, inner=sealed,
            settings_identity=frozen["config_identities"][read.provider])
        provider = NEWS_PROVIDERS[read.market]()
        provider.settings = settings
        at = datetime.fromisoformat(frozen['frozen_at'])
        engine = create_engine('sqlite://')
        SecurityMaster.__table__.create(engine)
        try:
            from app.services.exact_research_admission import PURPOSE
            ephemeral = frozen.get('execution_purpose') == PURPOSE and read.security['id'] is None
            with Session(engine, expire_on_commit=not ephemeral) as session:
                target = event_target(session, frozen['security_records'], read, exact_research=ephemeral)
                await EventAcquisition(transport, cutoff=at, max_attempts=1).collect(session, provider, target,
                    lookback_days=read.lookback_days, aliases=list(read.aliases),
                    **({'frozen_security':read.security} if ephemeral else {}))
        finally:
            engine.dispose()
        normalization = json.loads((path/'normalization.json').read_bytes())
        responses = list(path.glob('*.response.json'))
        if len(responses) != 1:
            if transport.pre_dispatch_terminal is not None:
                return dict(status="PRE_DISPATCH_DENIED", terminal=transport.pre_dispatch_terminal)
            raise ValueError('event_exact_response_receipt_required')
        receipt = json.loads(responses[0].read_bytes())
        def b64(p):
            return base64.b64encode(p.read_bytes()).decode()
        source = dict(read=read.model_dump(mode='json'), security_records=frozen['security_records'],
            response_receipt_b64=b64(responses[0]), normalization_b64=b64(path/'normalization.json'),
            raw_response_b64=b64(path/receipt['artifact']) if receipt.get('artifact') else None)
        durable_json(path/'bound-source.json', source, exclusive=True)
        return current_rows(root, frozen, dispatcher.plan, dispatcher.results).get(
            read.subject, dict(denial=normalization['denial'], current_run=True))

    try:
        await phase('stocks', lambda: bridge.command({'stocks': True}))
        for slot in close_slots:
            await phase('completed-close-' + slot.subject,
                lambda d=slot: collect_one(slot=d, settings=settings, sealed=sealed))
        if not kr_only:
            await phase('us-market', us_market)
        await phase('stock-native-replay', lambda: bridge.command({'replay-stocks': True}))
        if not us_only:
            await phase('kr-market', kr_market)
        for ticker, plan in frozen['candidate']['financial_plans'].items():
            await phase('financial-'+ticker, lambda t=ticker, p=plan: financial(t, p))
        for name in (('ecos',) if kr_only else PROVIDERS):
            await phase(name, lambda n=name: publication(n))
        if not regular_night and (not selected or frozen['candidate']['night_query_dates']):
            await phase('night', night)
        for read in frozen['news_reads']:
            await phase('event-'+read['subject'], lambda r=read: news(r))
        if frozen.get('valuation_slots'):
            from app.services.provider_native_valuation_acquisition import collect_native
            await phase('valuation', lambda: collect_native(frozen=frozen, settings=settings, sealed=sealed))
        if regular_night:
            from app.services.regular_kis_night import collect_regular_night, night_budget
            begin = now()
            optional_cutoff, state = night_budget(dispatcher.plan.frozen_at, begin, regular_night_cutoff,
                                                  regular_night_worker_reserve)
            durable_json(root/'kis-night-time-budget.json', dict(status=state, observed_at=begin.isoformat(),
                cutoff=optional_cutoff.isoformat(), mandatory_worker_reserve_seconds=regular_night_worker_reserve,
                source_deadline=regular_night_cutoff.isoformat()), exclusive=True)
            await phase('kis-night-rest', lambda: collect_regular_night(plan=dispatcher.plan, settings=settings,
                ledger=dispatcher.run_ledger, root=root, inner=inner, guard=guard, cutoff=optional_cutoff))
        for key, final in dispatcher.results.items():
            if final['status'] == 'PASS':
                consume_bound_result(root=dispatcher.root, plan=dispatcher.plan, logical_id=key, receipt_sha256=final['receipt_sha256'])
    except (SourceSafetyStop, SystemicStop) as exc:
        result['systemic_stop'] = {'error_class': type(exc).__name__, 'reason': str(exc)}
    finally:
        cleanup_failures = []
        try:
            for name, close in (('native', bridge.shutdown), ('transport', sealed.shutdown)):
                try:
                    await close()
                except Exception as exc:
                    cleanup_failures.append(dict(owner=name, error_class=type(exc).__name__))
            exit_receipt = bridge.exit_receipt
            if cleanup_failures or bridge.cleanup_failure is not None:
                exit_receipt = dict(receipt=exit_receipt, failures=cleanup_failures,
                    protocol_cleanup=bridge.cleanup_failure, status='CLEANUP_NOT_PROVEN')
            durable_json(root/'native-exit.json', exit_receipt, exclusive=True)
            provider_attempts = sum(len(r['attempts']) for r in dispatcher.results.values())
            if regular_night:
                from app.services.regular_kis_night import regular_night_dispatched_slots
                provider_attempts += len(regular_night_dispatched_slots(dispatcher.run_ledger, dispatcher.plan))
            durable_json(root/'acquisition-outcome.json', dict(completed_at=now().isoformat(), phases=result,
                logical_results=dispatcher.results, provider_attempts=provider_attempts,
                model_calls=0, production_side_effects=0), exclusive=True)
        finally:
            if test_worker is not None:
                test_worker.revoke()
        if cleanup_failures:
            raise SourceSafetyStop('native_acquisition_cleanup_not_proven')
    return result
