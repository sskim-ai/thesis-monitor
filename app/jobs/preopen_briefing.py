"""Prepare and freeze one opening briefing from a verified regular result."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from contextlib import ExitStack
from datetime import datetime, timezone
from os.path import abspath
from pathlib import Path

from app.jobs.unified_market_snapshot import (
    _local_lock, _local_model_binding, _local_model_runtime, _local_execution_profile, _verify_local_code_pin, read_local_configuration,
)
from app.services.kis_night_collection import KisNightCustodyError, record_kis_night_custody_failure
from app.services.preopen_base import read_preopen_base
from app.services.preopen_briefing import PREOPEN_COMPACT_V3, effective_view, preopen_window, render_briefing
from app.services.investor_display import DISPLAY_REVISION
from app.services.preopen_delivery import (
    _completed_manifest, deliver_preopen, freeze_opening, opening_guard, read_prior_news_coverage, reconcile_opening,
)
from app.services.preopen_b2_supplement import complete_supplement, prepare_supplement
from app.services.preopen_retained_filing import RetainedSecFiling, attach_retained_sec_filing
from app.services.preopen_retained_kis import RetainedKisOpening, attach_retained_kis_opening
from app.services.preopen_sources import collect_preopen_sources
from app.services.production_delivery import destination_fingerprint
from app.services.research_artifact_budget import plain_path
from app.services.scheduled_report_delivery import LIVE_REPORT_SEND, scheduled_report_destination, scheduled_report_notifier
from app.services.unified_run_artifacts import SECRET_KEY, durable_json
from app.services.unified_snapshot_contract import digest


LOCAL_PREVIEW_FINGERPRINT = digest({'destination': 'PREOPEN_LOCAL_NO_SEND'})
KIS_CUSTODY_STOP = 'kis-night-custody-failure.json'


def utc_now():
    return datetime.now(timezone.utc)


async def run_preopen(
    market, *, run_roots, preview_root, clock=utc_now, collect=False,
    shared_lease_path=None, settings=None, recipient_fingerprint=LOCAL_PREVIEW_FINGERPRINT, configuration=None,
    retained_sec_filing=None,
    retained_kis_opening=None,
):
    if retained_sec_filing is not None and (market != 'us' or collect):
        raise ValueError('opening_retained_filing_requires_offline_us')
    if retained_kis_opening is not None and (
            market != 'us' or collect or not 1 <= len(retained_kis_opening.receipt_sha256) <= 2):
        raise ValueError('opening_retained_kis_requires_bounded_offline_us')
    live_report = configuration is not None and getattr(configuration, 'mode', None) == LIVE_REPORT_SEND
    if live_report and (not collect or clock is not utc_now or not configuration.enabled
            or configuration.one_shot is not None or configuration.market != market
            or Path(configuration.run_root) != run_roots[market]
            or shared_lease_path != configuration.shared_lease_path):
        raise ValueError('preopen_live_report_requires_natural_configured_opening')
    window = preopen_window(market, clock())
    if window is None:
        return {'status': 'NO_RUN', 'reason': 'OUTSIDE_PREOPEN_WINDOW', 'normal_messages_sent': False}

    delivery_scope = dict(
        root=preview_root, market=market, opening_session=window.opening_session,
        recipient_fingerprint=recipient_fingerprint,
    )
    with opening_guard(root=preview_root, market=market, opening_session=window.opening_session) as opening:
        if opening is None:
            return {'status': 'ALREADY_RUNNING', 'normal_messages_sent': False}
        prior = await reconcile_opening(opening=opening, **delivery_scope)
        if prior is not None:
            return prior
        if plain_path(opening / KIS_CUSTODY_STOP).exists():
            return dict(status='STOPPED_NO_SEND', reason='KIS_NIGHT_LOCAL_CUSTODY_FAILURE',
                        normal_messages_sent=False, model_calls=0)
        fingerprint = None
        if live_report:
            _verify_local_code_pin(configuration)
            _, fingerprint = scheduled_report_destination(configuration)
            if recipient_fingerprint != fingerprint:
                raise ValueError('preopen_live_freeze_destination_mismatch')
            if settings is not None:
                settings = settings.model_copy(update={'notification_dry_run': True,
                    'unified_snapshot_live_delivery_authorized': False})
        result = await _prepare_opening(
            opening, market, window, run_roots, delivery_scope, clock=clock, collect=collect,
            shared_lease_path=shared_lease_path, settings=settings, configuration=configuration,
            retained_sec_filing=retained_sec_filing,
            retained_kis_opening=retained_kis_opening,
        )
        if not live_report or result.get('status') != 'COMPLETE' or result.get('investor_report') is None:
            return result
        # Only a freeze completed by this invocation can enter live delivery.
        try:
            manifest, _, _ = _completed_manifest(plain_path(preview_root), opening, market, window.opening_session)
            if manifest['scope']['destination_fingerprint'] != fingerprint:
                raise ValueError('preopen_live_freeze_destination_mismatch')
            notifier = scheduled_report_notifier(configuration, expected_fingerprint=fingerprint)
            remaining = (window.delivery_end - clock()).total_seconds()
            if remaining <= 0:
                return dict(result, report_delivery=dict(status='OPENING_DELIVERY_WINDOW_CLOSED',
                                                        normal_messages_sent=False))
            async with asyncio.timeout(remaining):
                live = await deliver_preopen(**(delivery_scope | dict(recipient_fingerprint=fingerprint)),
                    messages=manifest['messages'], metadata=manifest['metadata'],
                    dry_run=False, live_authorized=True, notifier=notifier)
        except Exception as exc:
            failure = dict(status='REPORT_DELIVERY_FAILED_NO_AUTOMATIC_RETRY', error_type=type(exc).__name__,
                           normal_messages_sent=None)
            durable_json(opening / 'report-delivery-failure.json', failure, exclusive=True)
            return dict(result, report_delivery=failure)
        from app.services.gmail_report_delivery import optional_gmail_report
        from app.services.production_delivery import record_channel_status
        telegram = {k: live[k] for k in (
            'status', 'normal_messages_sent', 'physical_count', 'completed_parts', 'uncertain_parts', 'manifest_path',
        ) if k in live}
        failed = live.get('telegram_failure')
        if failed:
            telegram.update({k: failed[k] for k in ('failed_part', 'http_status', 'transport_outcome', 'error_type')})
            telegram['normal_messages_sent'] = None
        if live.get('duplicate'):
            email = dict(status='NOT_ATTEMPTED')
        elif live['status'] != 'COMPLETE' and not failed:
            email = dict(status='NOT_ENABLED_OR_NO_SEND')
        elif clock() >= window.delivery_end:
            email = dict(status='OPENING_DELIVERY_WINDOW_CLOSED')
        else:
            email = await optional_gmail_report(root=opening/'gmail-delivery',
                run_id=manifest['session_sha256'], generation_id=manifest['session_sha256'],
                bundle_root=opening/'investor-report', receipt=manifest['metadata']['investor_report'],
                canonical_messages=manifest['messages'], settings=notifier.settings, live_report=True)
        record_channel_status(opening, telegram, email)
        return dict(result, gmail_delivery=email, report_delivery=telegram)


def _supplement_runtime(config, settings, plan, clock):
    if not plan.contexts:
        return None, None
    required = max(ctx.authorization.timeout_seconds + 30 for ctx in plan.contexts.values())
    if (plan.window.collection_end - clock()).total_seconds() < required:
        return None, 'INSUFFICIENT_PREPARATION_WINDOW'
    if settings is None:
        return None, 'MODEL_BINDING_UNAVAILABLE'
    profiles = {ctx.authorization.execution_profile for ctx in plan.contexts.values()}
    if len(profiles) != 1:
        return None, 'BASE_REQUEST_EXECUTION_POLICY_MISMATCH'
    contract, = profiles
    profile = _local_execution_profile(config)
    binding_pin = None
    if contract != profile.contract:
        binding_pin = getattr(config, 'preopen_model_bindings', {}).get(contract)
        if binding_pin is None:
            return None, 'BASE_REQUEST_EXECUTION_POLICY_MISMATCH'
        from app.services.vnext_execution_profile import profile_from_contract
        profile = profile_from_contract(contract)
    try:
        binding = (_local_model_binding(config) if binding_pin is None else
                   _local_model_binding(config, execution_profile=profile, model_binding=binding_pin))
        secrets = tuple(v.get_secret_value() if hasattr(v, 'get_secret_value') else str(v)
                        for k, v in settings.model_dump().items() if v and SECRET_KEY.search(k))
        root = _local_model_runtime(plan.frozen['invocation_run_id'], reuse_invocation=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None, 'MODEL_BINDING_UNAVAILABLE'
    return dict(binding=binding, runtime_root=root, spacing_root=root.parent / 'model-call-pacing', secrets=secrets), None


def _recovery_root(plan):
    if plan.contexts:
        try:
            return _local_model_runtime(plan.frozen['invocation_run_id'], reuse_invocation=True, existing=True)
        except (OSError, ValueError):
            pass
    return None


def _unavailable_supplements(base, status):
    return {ticker: {'status': status} for ticker, row in base.omitted.items()
            if row.get('status') == 'B2_UNISSUED_TIMEOUT'}


def _stop_for_kis_custody(opening, error):
    record_kis_night_custody_failure(opening / KIS_CUSTODY_STOP, error)
    return dict(status='STOPPED_NO_SEND', reason='KIS_NIGHT_LOCAL_CUSTODY_FAILURE',
                custody=error.receipt, normal_messages_sent=False, model_calls=0)


async def _complete_plan(plan, *, clock, runtime, unavailable):
    try:
        return await complete_supplement(
            plan, clock=clock, runtime=runtime, unavailable=unavailable,
            recovery_root=_recovery_root(plan) if runtime is None else runtime['runtime_root'],
        )
    except (OSError, ValueError):
        # An intent may already exist. Freeze the regular text; never re-enter
        # dispatch to discover whether this opening consumed its chance.
        rows = _unavailable_supplements(plan.base, 'OUTCOME_UNKNOWN')
        return rows, dict(worker_dispatched=None, statuses={t:r['status'] for t,r in rows.items()},
                          unknown=len(rows), invocation_run_id=plan.frozen.get('invocation_run_id'))


async def _prepare_opening(opening, market, window, run_roots, delivery_scope, *, clock, collect,
                           shared_lease_path, settings, configuration, retained_sec_filing=None,
                           retained_kis_opening=None):
    prepared_at = clock()
    base = read_preopen_base(run_roots[market], market, window.base_session, as_of=prepared_at)
    from app.services.preopen_roster import current_membership_rows
    current_subjects = None
    membership_status = "RETAINED_BASE_ONLY"
    unbased = ()
    if collect and configuration is not None and (
            getattr(configuration,"all_stage_timeout_retry",False) or getattr(configuration,"mode",None)==LIVE_REPORT_SEND):
        from app.jobs.unified_market_snapshot import _local_monitoring_subjects
        import sqlite3
        try:
            current_subjects, unbased = _local_monitoring_subjects(configuration, opening=True, base_cutoff=base.cutoff)
            membership_status = "CURRENT_OPERATING_ROSTER"
        except (OSError, ValueError, sqlite3.Error, AttributeError, TypeError):
            # Keep useful market observations, but do not publish an old list
            # as today's active membership when the read-only DB is unavailable.
            current_subjects = ()
            membership_status = "OPERATING_ROSTER_UNAVAILABLE"
    reusable = None if current_subjects is None else tuple(t for t in current_subjects if t not in unbased)
    roster, display_roster = current_membership_rows(base, current_subjects, unbased=unbased)
    source_execution = dict(contract='PREOPEN_SOURCE_EXECUTION_V1',
        collection_requested=bool(collect), prepared_at=prepared_at.isoformat(),
        lease_status='NOT_REQUESTED', collector_mode='RETAINED_ONLY',
        network_collector_started=False,
        skip_reason='NETWORK_NOT_REQUESTED' if not collect else None)
    plan = None
    supplements = {}
    report = {}
    supplement_status = None
    enabled = (collect and clock is utc_now and configuration is not None and configuration.enabled
               and configuration.preopen_b2_completion_enabled and configuration.one_shot is None
               and configuration.market == market and Path(configuration.run_root) == run_roots[market])
    selected_status = getattr(base, 'selected_status', None) or base.status
    if (enabled and base.is_current and selected_status == 'PARTIAL'
            and getattr(base, 'selected_kind', 'REGULAR') != 'REGULAR_BACKFILL'):
        try:
            _verify_local_code_pin(configuration)
        except (OSError, ValueError, subprocess.SubprocessError):
            supplement_status = 'CODE_PIN_UNAVAILABLE'
        else:
            try:
                plan = prepare_supplement(opening, market, window, base, run_roots[market], now=clock(),
                    **({"current_subjects":reusable} if reusable is not None else {}))
            except (OSError, ValueError):
                supplement_status = 'BASE_RENDER_INPUT_UNAVAILABLE'
        if supplement_status:
            supplements = _unavailable_supplements(base, supplement_status)
    source_scope = dict(
        opening_session=window.opening_session, rows=roster,
        cutoff=window.collection_end, run_roots=run_roots, clock=clock,
        base_cutoff=base.cutoff if base.is_current else None, settings=settings,
    )
    sources = None
    source_status = None
    if collect and clock() < window.collection_end:
        with ExitStack() as lease:
            try:
                if shared_lease_path is None:
                    raise FileNotFoundError
                lease.enter_context(_local_lock(shared_lease_path, existing=True))
            except BlockingIOError:
                source_status = 'LOCK_BUSY'
                source_execution.update(lease_status='BUSY', skip_reason='SHARED_LEASE_BUSY')
            except OSError:
                source_status = 'UNAVAILABLE'
                source_execution.update(lease_status='UNAVAILABLE', skip_reason='SHARED_LEASE_UNAVAILABLE')
            else:
                source_execution.update(lease_status='ACQUIRED', collector_mode='NETWORK_ENABLED')
                try:
                    # Each request uses the collector's shared deadline. Completed
                    # observations survive a later source's cutoff or timeout.
                    prior_news = read_prior_news_coverage(**delivery_scope, before=clock())
                    source_execution['network_collector_started'] = True
                    sources = await collect_preopen_sources(market, **source_scope, enable_network=True,
                        capture_directory=opening / 'source', prior_news_coverage=prior_news,
                        active_roster_confirmed=membership_status == 'CURRENT_OPERATING_ROSTER')
                except KisNightCustodyError as exc:
                    return _stop_for_kis_custody(opening, exc)
                except TimeoutError:
                    source_status = 'TIMEOUT'
                    source_execution['skip_reason'] = 'COLLECTOR_TIMEOUT'
                except (ImportError, OSError, ValueError):
                    source_status = 'UNAVAILABLE'
                    source_execution['skip_reason'] = 'COLLECTOR_UNAVAILABLE'
                if plan is not None:
                    runtime, unavailable = _supplement_runtime(configuration, settings, plan, clock)
                    supplements, report = await _complete_plan(plan, clock=clock, runtime=runtime,
                                                               unavailable=unavailable)
                    plan = None
    elif collect:
        source_status = 'TIMEOUT'
        source_execution['skip_reason'] = 'COLLECTION_DEADLINE_REACHED'

    if plan is not None:
        supplements, report = await _complete_plan(
            plan, clock=clock, runtime=None,
            unavailable='INSUFFICIENT_PREPARATION_WINDOW' if source_status == 'TIMEOUT' else source_status,
        )
    if sources is None:
        if collect:
            source_execution['collector_mode'] = 'RETAINED_FALLBACK'
        try:
            sources = await collect_preopen_sources(market, **source_scope, enable_network=False)
        except KisNightCustodyError as exc:
            return _stop_for_kis_custody(opening, exc)
        if source_execution['network_collector_started']:
            # A failed collector may already have transmitted and retained HTTP
            # evidence. The offline fallback's zero cannot describe the whole
            # opening. Preserve the uncertainty instead of fabricating a zero.
            sources['collection_report'] = dict(sources.get('collection_report') or {},
                network_requested=True, captured_http_attempts=None,
                http_count_status='PRIOR_COLLECTOR_OUTCOME_UNKNOWN', zero_http_reasons=[],
                logical_read_attempts=None, prior_collector_outcome='UNCONFIRMED',
                fallback_mode='RETAINED_ONLY')
    if source_status:
        sources['coverage'].append({'topic': 'market', 'provider': 'preopen', 'status': source_status})
    sources['execution_report'] = source_execution

    generated_at = clock()
    if retained_sec_filing is not None:
        attach_retained_sec_filing(sources, roster, retained_sec_filing,
            base_cutoff=source_scope['base_cutoff'], cutoff=min(window.collection_end, generated_at))
    if retained_kis_opening is not None:
        attach_retained_kis_opening(sources, roster, retained_kis_opening, opening / 'source',
            session=window.opening_session, start=window.collection_start,
            cutoff=min(window.collection_end, generated_at))
    if current_subjects is not None:
        supplements = {t:r for t,r in supplements.items() if t in reusable}
        # Retained provider observations cannot re-introduce removed subjects.
        for key in ("events", "quotes"):
            if isinstance(sources.get(key), dict):
                sources[key] = {t:r for t,r in sources[key].items() if t in reusable}
        sources["coverage"] = [r for r in sources["coverage"] if r.get("topic") == "market" or not r.get("ticker") or r["ticker"] in reusable]
    view = effective_view(market, base, supplements)
    messages = render_briefing(market, window, base, sources, generated_at, effective=view, roster=display_roster,
                              monitoring_roster_status=membership_status if current_subjects is not None else None,
                              presentation_version=PREOPEN_COMPACT_V3, display_revision=DISPLAY_REVISION)
    from app.services.investor_report import write_report_bundle
    from app.services.investor_report_integration import opening_report_context
    from app.services.preopen_delivery import render_preopen_messages

    messages = render_preopen_messages([dict(message, NO_SEND=True) for message in messages])
    investor_report = write_report_bundle(opening / 'investor-report', messages,
        report_context=opening_report_context(market, window, base, sources, generated_at, view,
            current_monitoring_subjects=current_subjects, unbased=unbased))
    return await freeze_opening(
        opening=opening, **delivery_scope, messages=messages,
        metadata=dict(
            expected_base_session=window.base_session.isoformat(),
            base_session=base.session.isoformat() if base.session else None,
            base_status=base.status, base_generation_id=base.generation_id,
            expected_cycle_status=getattr(base, 'expected_cycle_status', base.status),
            selected_base_status=getattr(base, 'selected_status', None) or base.status,
            selected_base_kind=getattr(base, 'selected_kind', None),
            base_selection_reason=getattr(base, 'selection_reason', None),
            base_selection_diagnostics=getattr(base, 'selection_diagnostics', ()),
            lookup_roster_source=getattr(base, 'lookup_source', None),
            base_source_generation_id=base.source_generation_id, base_code_commit=base.code_commit,
            subjects=list(base.subjects),
            monitoring_roster_status=membership_status,
            awaiting_new_base=list(unbased),
            current_monitoring_subjects=list(current_subjects) if current_subjects is not None else None,
            base_messages_sha256=base.messages_sha256,
            base_cutoff=base.cutoff.isoformat() if base.cutoff else None,
            base_completed_at=base.completed_at.isoformat() if base.completed_at else None,
            generated_at=generated_at.isoformat(), collection_end=window.collection_end.isoformat(),
            delivery_end=window.delivery_end.isoformat(), within_delivery_window=generated_at < window.delivery_end,
            source_coverage=sources['coverage'], source_requests=sources.get('requests', {}),
            source_requests_status=('PRIOR_COLLECTOR_OUTCOME_UNKNOWN' if
                sources.get('collection_report', {}).get('prior_collector_outcome') == 'UNCONFIRMED'
                else 'COLLECTOR_REPORTED'),
            source_execution=source_execution, source_collection_report=sources.get('collection_report'),
            presentation_version=PREOPEN_COMPACT_V3, display_revision=DISPLAY_REVISION,
            investor_report=investor_report,
            investor_report_directory=(opening / 'investor-report').relative_to(
                plain_path(delivery_scope['root'])).as_posix(),
            briefing_subjects=[m['message_id'] for m in messages if m['message_id'] not in
                               {f'MARKET_{market.upper()}', f'SUMMARY_{market.upper()}'}],
            source_receipts=sources.get('source_receipts', []),
            **({'night_futures': sources['night_futures']} if 'night_futures' in sources else {}),
            market_observations=[{k: v for k, v in row.items() if k != 'source_url'}
                                 for row in sources['market']],
            event_references={ticker: [{k: v for k, v in event.items() if k != 'url' or event.get('official')}
                                       for event in events]
                              for ticker, events in sources['events'].items()},
            model_calls=report.get('worker_dispatched', 0), supplement=report,
            supplement_status=supplement_status, query_subjects=[row['ticker'] for row in roster],
            **view.metadata,
        ),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market', choices=('kr', 'us'), required=True)
    parser.add_argument('--kr-run-root', type=Path, required=True)
    parser.add_argument('--us-run-root', type=Path, required=True)
    parser.add_argument('--preview-root', type=Path, required=True)
    parser.add_argument('--at', type=datetime.fromisoformat, help='Offline replay clock with offset')
    parser.add_argument('--collect', action='store_true', help='Enable existing incremental sources')
    parser.add_argument('--configuration', type=Path, help='Existing regular config for this market')
    parser.add_argument('--retained-sec-filing', nargs=3, metavar=('SOURCE_DIR', 'SUBMISSIONS_SHA', 'PRIMARY_SHA'),
                        help='Replay one retained SEC opening filing in an offline US preview')
    parser.add_argument('--retained-kis-opening', nargs='+', metavar='SOURCE_DIR_OR_RECEIPT_SHA',
                        help='Replay a source directory and one or two KIS WS receipt pins in an offline US preview')
    args = parser.parse_args()
    if args.at and args.at.utcoffset() is None:
        parser.error('--at requires a timezone offset')
    if args.collect and (args.at or args.configuration is None):
        parser.error('--collect requires the local regular --configuration and a current clock')
    if args.retained_sec_filing and (args.market != 'us' or args.at is None or args.collect):
        parser.error('--retained-sec-filing requires an offline US --at replay')
    if args.retained_kis_opening and (args.market != 'us' or args.at is None or args.collect
            or len(args.retained_kis_opening) not in {2, 3}):
        parser.error('--retained-kis-opening requires offline US --at, source directory, and one or two receipt pins')

    run_roots = {'kr': Path(abspath(args.kr_run_root)), 'us': Path(abspath(args.us_run_root))}
    settings = lease = config = None
    fingerprint = LOCAL_PREVIEW_FINGERPRINT
    clock = (lambda: args.at) if args.at else utc_now
    if args.configuration is not None and preopen_window(args.market, clock()) is not None:
        from app.config import Settings

        config = read_local_configuration(args.configuration, args.market)
        if not config.enabled or config.one_shot or Path(config.run_root) != run_roots[args.market]:
            parser.error('--configuration must be the enabled regular config for the selected run root')
        lease = config.shared_lease_path
        try:
            settings = Settings(_env_file=config.settings_env_file)
        except (OSError, ValueError):
            # An optional provider credential file cannot prevent the base preview.
            lease = None
        if settings and settings.telegram_chat_id and settings.telegram_bot_token:
            fingerprint = destination_fingerprint(recipient=settings.telegram_chat_id, token=settings.telegram_bot_token)
    result = asyncio.run(run_preopen(
        args.market, run_roots=run_roots, preview_root=Path(abspath(args.preview_root)), clock=clock,
        collect=args.collect, shared_lease_path=lease, settings=settings, recipient_fingerprint=fingerprint,
        configuration=config if args.collect and not args.at else None,
        retained_sec_filing=RetainedSecFiling(Path(args.retained_sec_filing[0]), *args.retained_sec_filing[1:])
            if args.retained_sec_filing else None,
        retained_kis_opening=RetainedKisOpening(Path(args.retained_kis_opening[0]),
                                               tuple(args.retained_kis_opening[1:]))
            if args.retained_kis_opening else None,
    ))
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
