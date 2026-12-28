"""Native acquisition transports with bounded child ownership and raw receipts."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import sys
import time

import httpx

from app.services.canonical_source_acquisition import acquire_all
from app.services.production_source_context import POLICY
from app.services.production_source_dispatch import ProductionSourceDispatcher
from app.services.production_source_seal import read
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest
from app.services.unified_live_source_transport import SourceSafetyStop

ROOT = Path(__file__).resolve().parents[2]


def _regular_dart_root(root, frozen, identity):
    """Read regular filings from the market root; write only into this Source."""
    from app.services.research_artifact_budget import plain_path
    from app.services.prospective_class_c_owner import SCOPE

    if root.name == 'source' and re.fullmatch(r'kr-[0-9]{4}-[0-9]{2}-[0-9]{2}', root.parent.name):
        return root.parent.parent

    # A configured backfill adds one-shot/<session>/<tag> under that same root.
    run = plain_path(root).parent
    session = frozen.get('sessions', {}).get('kr')
    tag = run.name
    master = f'local-kr-{session}-once-{tag}'
    if (root.name != 'source' or run.parent.parent.name != 'one-shot'
            or run.parent.name != session or session != frozen.get('query_kst_date')
            or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', session)
            or not re.fullmatch('kr-' + session.replace('-', '') + '-[a-z0-9]{8}', tag)
            or frozen.get('execution_purpose') != SCOPE or frozen.get('selected_market') != 'kr'
            or identity.get('send') is not False or identity.get('plan_http_market') != 'kr'
            or not master == frozen.get('master_id') == identity.get('master_id')
            or not master + '-source' == frozen.get('generation_id') == identity.get('children', {}).get('kr', {}).get('generation')
            or frozen.get('shared_run_ledger') != dict(path=str(run/'campaign.jsonl'), identity_sha256=digest(identity))):
        raise ValueError('dart_report_regular_run_root_required')
    return run.parent.parent.parent


def require_selected_issuer_scope(root, frozen, rebuilt, runtime_cap):
    from app.services.issuer_business_bridge import issuer_identity_errors
    from app.services.selected_source_plan import require_issuer_descriptors

    path='static/official-security-identity.json'
    candidate=rebuilt['candidate']
    dependency=require_issuer_descriptors(rebuilt['plan'],candidate)
    roles=runtime_cap.get('market_subjects',{}).get('us',())
    try:
        raw=(root/path).read_bytes()
        official=json.loads(raw)
        if (candidate==frozen['candidate'] and '000660' in roles
                and sha256_bytes(raw)==frozen.get('protected_input_hashes',{}).get(path)
                and not issuer_identity_errors(target=candidate['financial_plans']['SKHY']['security'],
                    source=candidate['financial_plans']['000660']['security'],official=official,
                    expected_official_sha256=dependency.official_identity_sha256,
                    cutoff=dependency.cutoff.isoformat())):
            return dependency
    except (OSError, TypeError, KeyError, ValueError):
        pass
    raise ValueError('PLAN_INCOMPLETE:us:issuer_auxiliary')


# tokenP is shared by the optional night feed and the KR fundamentals worker.
# Keep the original Source cutoff and fallback spacing if sharing is disabled.
_KIS_TOKEN_INTERVAL = 60.0


def _kis_worker_reserve(plan, night, *, valid_shared_token=False):
    if plan is None:
        return 0
    seconds = plan['data_max'] * plan['minimum_spacing_seconds'] + plan['timeout_seconds'] + 10
    # Protect the mandatory worker when the optional fetch may need to issue a token.
    if not valid_shared_token and 'auth' in night['chart']['slots']:
        seconds += _KIS_TOKEN_INTERVAL
    return seconds


async def _space_kis_auth(outcome, *, deadline):
    """Count elapsed work since this run's actual auth response, including cleanup."""
    phase = outcome['phases'].get('kis-night-rest') or {}
    rows = (phase.get('value') or {}).get('attempts', ())
    auth = [r for r in rows if r['slot'] == 'auth']
    if not auth:
        return
    received = datetime.fromisoformat(auth[-1]['received_at'])
    elapsed = (datetime.now(timezone.utc) - received).total_seconds()
    wait = max(0.0, _KIS_TOKEN_INTERVAL - max(0.0, elapsed))
    if wait:
        if time.monotonic() + wait >= deadline:
            raise ValueError('production_kis_auth_spacing_exceeds_source_deadline')
        await asyncio.sleep(wait)


async def acquire_kis_worker(*, root, frozen, plan, credentials, remaining, run_ledger=None, kis_shared_token_cache_dir=None):
    path = root / "production-frozen-source-plan.json"
    if frozen.get('scope')=='SELECTED_ORIGINAL_RESEARCH_V1':
        if run_ledger is None or frozen.get('shared_run_ledger')!=run_ledger.worker_binding():
            raise ValueError('selected_kis_shared_budget_required_before_worker')
    frame = dict(contract="production-kis-worker-authorization-v1", root=str(root),
        frozen_sha256=sha256_bytes(path.read_bytes()), plan_sha256=digest(plan), seconds_remaining=remaining,
        credentials=dict(app_key=credentials["kis"][0], app_secret=credentials["kis"][1]))
    if kis_shared_token_cache_dir:
        frame["kis_shared_token_cache_dir"] = kis_shared_token_cache_dir
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
    env.update(PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", THESIS_MONITOR_ENV_FILE="",
        DATABASE_URL="sqlite://", NOTIFICATION_DRY_RUN="true", ENABLE_LIVE_PROVIDERS="false",
        UNIFIED_SNAPSHOT_ENABLED="false")
    from app.services.exact_research_lease import exact_research_spawn_options
    process = await asyncio.create_subprocess_exec(sys.executable, "-B", "-m", "app.jobs.production_kis_worker",
        cwd=ROOT, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, **exact_research_spawn_options())
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps(frame).encode()), remaining)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        durable_json(root / "kis-worker-exit.json", dict(status="INTERRUPTED", child_reaped=True), exclusive=True)
        raise
    finally:
        frame["credentials"].clear()
    try:
        diagnostic = json.loads(stdout) if len(stdout) <= 4096 else {}
        if not isinstance(diagnostic, dict):
            diagnostic = {}
    except (ValueError, UnicodeError):
        diagnostic = {}
    terminal_ok = diagnostic.get('terminal') == 'KIS_FRESH_ACQUISITION_COMPLETE_REPLAY_REQUIRED'
    from app.services.kis_shared_token import TOKEN_EXPIRED
    token_expired = diagnostic.get('terminal') == TOKEN_EXPIRED
    error_type = diagnostic.get('error_type', '')
    receipt = dict(status="PASS" if process.returncode == 0 and terminal_ok else "FAIL",
        returncode=process.returncode, stage='KIS_WORKER', child_reaped=True, generation_id=frozen["generation_id"],
        error_type=error_type if type(error_type) is str and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,79}', error_type) else 'UNREPORTED',
        stdout_bytes=len(stdout), stderr_bytes=len(stderr),
        stdout_sha256=sha256_bytes(stdout), stderr_sha256=sha256_bytes(stderr))
    if token_expired:
        receipt['failure_code'] = TOKEN_EXPIRED
    elif diagnostic.get('terminal') == 'TRANSPORT_FAILURE':
        # The worker emits only a safe terminal enum. Keep the existing
        # campaign stop and exception contract; expose the cause in the receipt.
        receipt['failure_code'] = 'KIS_TRANSPORT_FAILURE'
    durable_json(root / "kis-worker-exit.json", receipt, exclusive=True)
    if process.returncode != 0 or not terminal_ok:
        if run_ledger is not None:run_ledger.stop('KIS_WORKER_FAILED')
        if token_expired:
            raise ValueError("production_kis_token_expired")
        raise ValueError("production_kis_acquisition_failed")


class NativeProductionSourceTransport:
    def __init__(self, settings, *, http_transport_factory=None, kis_worker=acquire_kis_worker,
                 run_ledger=None, registration_owner=None, source_policy=None, native_settings=None):
        self.settings = settings
        self.http_transport_factory = http_transport_factory or (lambda: httpx.AsyncHTTPTransport(retries=0))
        self.kis_worker = kis_worker
        self.run_ledger,self.registration_owner,self.source_policy=run_ledger,registration_owner,source_policy
        self.native_settings = native_settings

    async def collect(self, *, root, frozen, compiler, kis_plan, credentials, deadline, retained_sec=None):
        plan_path = root / "production-frozen-source-plan.json"
        initial = sha256_bytes(plan_path.read_bytes())

        def guard():
            if time.monotonic() >= deadline:
                raise SourceSafetyStop('source_deadline_exceeded')
            if sha256_bytes(plan_path.read_bytes()) != initial:
                raise SourceSafetyStop('source_frozen_plan_drift')

        options=dict(plan=frozen['plan'],root=root/'dispatch',compiler_args=compiler,kis_plan=kis_plan,
            config_identities=frozen['config_identities'],credential_presence={k:all(v) for k,v in credentials.items()},
            repository_root=ROOT,secrets=tuple(v for values in credentials.values() for v in values if v!='NO_CREDENTIAL_REQUIRED'))
        selected=frozen.get('scope')=='SELECTED_ORIGINAL_RESEARCH_V1'
        retained_pins = {t:sorted((entry['proof']['pin'] for entry in items.values()),key=digest)
                         for t,items in (retained_sec or {}).items() if items}
        if (retained_pins != frozen.get('retained_sec_documents',{}) or (retained_pins and
                (not selected or frozen.get('selected_market')!='us'
                 or set(retained_pins)-set(frozen['candidate']['financial_plans'])))):
            raise ValueError('production_retained_sec_frozen_scope_mismatch')
        if selected:
            if self.run_ledger is None or self.registration_owner is None or self.source_policy is None:
                raise ValueError('selected_original_transport_ledger_and_registration_required')
            from app.services.selected_source_dispatch import SelectedSourceDispatcher
            from app.services.selected_source_plan import request_budget,compile_selected_plan
            rebuilt=compile_selected_plan(compiler_args=compiler,kis_plan=kis_plan)
            night_plan = rebuilt['plan'].kis_night_rest
            if night_plan is not None and self.settings.kis_kr_night_rest_enabled is not True:
                from app.services.regular_kis_night import regular_night_slots
                if regular_night_slots(night_plan, at=rebuilt['plan'].frozen_at):
                    raise ValueError('regular_kis_night_settings_not_enabled')
            if frozen.get('selected_market') == 'kr':
                from app.services.selected_kis_sources import require_persisted_plan
                require_persisted_plan(root, kis_plan, rebuilt['plan'])
            if frozen.get('selected_market')=='us' and 'SKHY' in rebuilt['plan'].subjects:
                require_selected_issuer_scope(root,frozen,rebuilt,self.run_ledger.identity['runtime_cap'])
            dispatcher=SelectedSourceDispatcher(**options,registration_owner=self.registration_owner,
                policy=self.source_policy,approved_plan_sha256=rebuilt['plan'].plan_sha256,
                approved_provider_caps=request_budget(rebuilt,kis_plan)['providers'],guard=guard,
                enabled=True,run_ledger=self.run_ledger)
            if any(d.endpoint_operation == 'dart_report' for d in dispatcher.plan.descriptors):
                from app.services.retained_dart_reports import DartReportStore
                # The regular job writes <run_root>/kr-<session>/source.
                from app.services.exact_research_admission import PURPOSE
                if dispatcher.plan.purpose == PURPOSE:
                    retained_root = Path(frozen['research_kr_archive_root'])
                    if not retained_root.is_absolute() or any(p.is_symlink() for p in (retained_root,*retained_root.parents)):
                        raise ValueError('exact_research_dart_archive_path_denied')
                else:
                    retained_root = _regular_dart_root(root, frozen, self.run_ledger.identity)
                dispatcher.dart_report_store = DartReportStore(retained_root, source_root=root)
        else:
            if self.run_ledger is not None:
                raise ValueError('selected_campaign_cannot_enter_full22_transport')
            dispatcher=ProductionSourceDispatcher(**options)

        shared = getattr(self.settings,'kis_shared_token_cache_dir',None)
        valid_shared_token = False
        if shared and kis_plan is not None and selected and dispatcher.plan.kis_night_rest is not None:
            from app.services.kis_shared_token import KisSharedTokenStore
            valid_shared_token = bool(KisSharedTokenStore(shared).valid(credentials['kis'],
                datetime.now(timezone.utc) + timedelta(seconds=max(0, deadline-time.monotonic()))))
        await acquire_all(root=root, frozen=frozen, settings=self.settings, dispatcher=dispatcher,
            inner=self.http_transport_factory(), policy=self.source_policy or POLICY, guard=guard, native_settings=self.native_settings, **(
                dict(retained_sec=retained_sec) if retained_pins else {}), **(
                dict(regular_night_cutoff=datetime.now(timezone.utc) + timedelta(seconds=max(0, deadline-time.monotonic())),
                     regular_night_worker_reserve=_kis_worker_reserve(kis_plan, dispatcher.plan.kis_night_rest,
                         valid_shared_token=valid_shared_token))
                if selected and dispatcher.plan.kis_night_rest is not None else {}))
        outcome = read(root / "acquisition-outcome.json")
        if "systemic_stop" in outcome["phases"]:
            raise ValueError("production_source_systemic_stop")
        if kis_plan is not None:
            guard()
            if not shared and selected and dispatcher.plan.kis_night_rest is not None:
                await _space_kis_auth(outcome, deadline=deadline)
                guard()
            await self.kis_worker(root=root, frozen=frozen, plan=kis_plan, credentials=credentials,
                                  remaining=min(600, deadline - time.monotonic()),
                                  **({'run_ledger':self.run_ledger} if selected else {}),
                                  **({'kis_shared_token_cache_dir':shared} if shared else {}))
        return outcome
