"""The selected regular Source's optional Korean night receipt family."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter

from app.jobs.probe_krx_night_futures import (
    KRX_FUTURES_DAILY_URL, USER_AGENT, _attach_fetch_telemetry,
    _parse_row, _rows, exact_payload_error, parse_krx_futures_payloads,
)
from app.macro.providers.base import MacroProviderResult
from app.macro.providers.krx import materialize_night_probe
from app.services.kis_night_collection import (
    KIS_AUTH_PATH, KIS_MASTER_URL, KIS_ORIGIN, KIS_QUOTE_PATH, NightPlan, NightRequest,
    collect_kis_night, copy_kis_night_admissions, execute_kis_night_request,
    kis_night_cache_path, original_contracts_for_plan, prepare_kis_night,
)
from app.services.night_futures_product_scope import PRODUCT_METADATA
from app.services.night_futures_session_mapping_service import KST
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest

KIS_PROVIDER = 'kis_night_rest'
KRX_PROVIDER = 'krx_night_futures'
CONTRACT = 'selected-regular-kr-night-rest-v1'
COLLECTION_SLICE_SECONDS = 25


def night_budget(start, now, source_deadline, worker_reserve):
    slice_cutoff = min(now + timedelta(seconds=COLLECTION_SLICE_SECONDS),
                       source_deadline - timedelta(seconds=worker_reserve))
    return max(start, slice_cutoff), ('PLANNED_IF_NEEDED' if slice_cutoff > now + timedelta(seconds=2)
                                    else 'NO_OPTIONAL_TIME_KEEP_ELIGIBLE_ORIGINALS')


def night_source_policy(policy):
    from app.services.unified_source_policy import UnifiedSourcePolicy
    return UnifiedSourcePolicy(policy.allowed_providers | {'kis'})


def regular_night_endpoints(*, krx_available):
    def route(url, label, method):
        uri = urlsplit(url)
        return dict(endpoint=label, host=uri.hostname, prefix=uri.path, ports=[uri.port or 443], methods=[method])

    result = {KIS_PROVIDER: [route(KIS_ORIGIN + KIS_AUTH_PATH, 'KIS_NIGHT_AUTH', 'POST'),
                            route(KIS_ORIGIN + KIS_QUOTE_PATH, 'KIS_NIGHT_CHART', 'GET'),
                            route(KIS_MASTER_URL, 'KIS_NIGHT_MASTER', 'GET')]}
    if krx_available:
        result[KRX_PROVIDER] = [route(KRX_FUTURES_DAILY_URL, 'KRX_NIGHT_FALLBACK', 'GET')]
    return result


def _fallback_dates(plan):
    return (plan.session.night_session_business_date, plan.session.krx_regular_business_date) if plan.session else ()


def _krx_paths(directory, target):
    return directory / f'krx-{target}.body', directory / f'krx-{target}.json'


def read_retained_krx_night_partition(directory, target, cutoff, session):
    body, meta = (plain_path(p) for p in _krx_paths(directory, target))
    if body.stat().st_size > 2 * 1024 * 1024 or meta.stat().st_size > 16384:
        raise ValueError('krx_night_fallback_retention_limit')
    receipt = json.loads(meta.read_bytes())
    raw = body.read_bytes()
    _krx_payload(raw, receipt, target, session, cutoff)
    return raw, receipt


def make_regular_night_plan(at, *, settings, kr_run_root):
    path = kis_night_cache_path({'kr': kr_run_root}, settings)
    if path is None or not path.is_absolute():
        raise ValueError('regular_kis_night_cache_unavailable')
    plan = prepare_kis_night(as_of=at, cache_directory=path, settings=settings)
    pinned, captures, slots = {}, {}, []
    for target in _fallback_dates(plan):
        try:
            raw, receipt = read_retained_krx_night_partition(path, target, at, plan.session)
        except (ValueError, OSError, KeyError, TypeError):
            if settings.krx_open_api_key and any(f'{p}:D' not in plan.cache_keys for p in PRODUCT_METADATA):
                slots.append(target.isoformat())
        else:
            pinned[target.isoformat()] = digest(receipt)
            captures[target] = raw, receipt
    if captures:
        contracts = original_contracts_for_plan(plan, path)
        day_references = krx_same_contract_day_references(captures, plan.session, contracts, plan.evidence, at)
        if day_references:
            plan = prepare_kis_night(as_of=at, cache_directory=path, settings=settings, day_references=day_references)
    return dict(contract=CONTRACT, chart=plan.to_wire(), cache_directory=str(path),
                krx_slots=slots, retained_krx=pinned)


def regular_night_slots(value, *, at):
    if set(value) != {'contract', 'chart', 'cache_directory', 'krx_slots', 'retained_krx'} or value['contract'] != CONTRACT:
        raise ValueError('regular_kis_night_plan_contract')
    plan = NightPlan.from_wire(value['chart'])
    date_keys = [x.isoformat() for x in _fallback_dates(plan)]
    raw_fallback = value['krx_slots']
    pinned = value['retained_krx']
    if (plan.as_of != at or not Path(value['cache_directory']).is_absolute()
            or not isinstance(pinned, dict) or set(pinned) - set(date_keys)
            or any(len(sha) != 64 or set(sha) - set('0123456789abcdef') for sha in pinned.values())
            or set(pinned) & set(raw_fallback) or raw_fallback != [x for x in date_keys if x in raw_fallback]):
        raise ValueError('regular_kis_night_plan_scope')
    return {**{'kis-night:' + slot: KIS_PROVIDER for slot in plan.slots},
            **{'kis-night-krx:' + target: KRX_PROVIDER for target in raw_fallback}}


def _krx_payload(raw, receipt, target, session, cutoff):
    try:
        requested, received = (datetime.fromisoformat(receipt[key]) for key in ('requested_at', 'received_at'))
        minimum = (session.ends_at if target == session.night_session_business_date
                   else datetime.combine(target, time(15, 45), KST))
        ref = receipt['ref']
        opening_ref = bool(receipt.get('source_contract') == 'opening-source-capture' and re.fullmatch(
            r'source/receipt-[a-f0-9]{64}\.json', ref))
        if opening_ref:
            original = receipt['original_opening_receipt']
            request = original['request']
            url = urlsplit(KRX_FUTURES_DAILY_URL)
            expected_params = [('basDd', target.strftime('%Y%m%d'))]
            if (ref != 'source/receipt-' + digest(original) + '.json'
                    or original['body_status'] != 'RETAINED' or original['provider'] != KRX_PROVIDER
                    or original['provider_raw_date'] != target.isoformat() or receipt['requested_date'] != target.isoformat()
                    or request['method'] != 'GET' or request['host'] != url.hostname or request['path'] != url.path
                    or [tuple(pair) for pair in request['params']] != expected_params
                    or original['raw_bytes'] != len(raw) or original['raw_sha256'] != receipt['artifact_sha256']
                    or any(original[key] != receipt[key] for key in ('http_status', 'requested_at', 'received_at'))):
                raise ValueError('opening_krx_night_original_receipt_mismatch')
        if (receipt['provider'] != KRX_PROVIDER or receipt['http_status'] != 200
                or not (ref == f'krx-{target}.json' or opening_ref) or receipt['artifact_sha256'] != sha256_bytes(raw)
                or not minimum <= requested <= received <= cutoff or len(raw) > 2 * 1024 * 1024):
            raise ValueError('krx_night_fallback_receipt_mismatch')
        payload = json.loads(raw)
        if exact_payload_error(payload, target):
            raise ValueError('krx_night_fallback_exact_date_unqualified')
        return payload
    except (KeyError, TypeError) as exc:
        raise ValueError('krx_night_fallback_receipt_mismatch') from exc


def project_krx_fallback(captures, session, cutoff):
    """Replay just the ended NIGHT and its DAY using the original KRX pairing owner."""
    if session is None or any(d not in {session.night_session_business_date, session.krx_regular_business_date} for d in captures):
        return {}
    payloads = {}
    for target, (raw, receipt) in captures.items():
        try:
            payloads[target] = _krx_payload(raw, receipt, target, session, cutoff)
        except (ValueError, OSError):
            continue
    if len(payloads) != 2:
        return {}
    hashes = {target: captures[target][1]['artifact_sha256'] for target in payloads}
    fetched_at = max(datetime.fromisoformat(captures[d][1]['received_at']) for d in payloads)
    probe = parse_krx_futures_payloads(payloads, fetched_at=fetched_at,
        queried_dates=list(payloads), payload_sha256_by_date=hashes)
    if not probe.night_session_usable or probe.source_date != session.night_session_business_date:
        return {}
    _attach_fetch_telemetry(probe, payloads=payloads, expected_session=session.night_session_business_date,
                            observation_time=session.ends_at)
    probe.session_freshness = 'fresh'
    probe.live_source = True
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(prefix='regular-krx-night-exact-') as path:
        market = TypeAdapter(MacroProviderResult).dump_python(
            materialize_night_probe(probe, history_directory=Path(path), night_end_dates=True), mode='json')
    projected = {}
    for obs in market['observations']:
        raw = obs['raw_payload']
        contract = raw['contract_code']
        expiry = (raw.get('contract_maturity') or '').replace('-', '')
        from app.services.kis_night_rest import _valid_isin, kis_delivery_expiry
        last_trade = kis_delivery_expiry(expiry)
        identity = PRODUCT_METADATA[raw['product']]
        if (not last_trade or session.ui_session_start_date >= last_trade
                or not contract.startswith(identity.isin_prefix) or not _valid_isin(contract)):
            continue
        projected[raw['product']] = dict(obs, **raw, provider=KRX_PROVIDER, contract_isin=contract,
            provider_date_convention='completed_session_end_date', session_start_at=session.starts_at.isoformat(),
            session_end_at=session.ends_at.isoformat(), retrieved_at=fetched_at.isoformat(),
            comparison_reason='DAY_CLOSE_VERIFIED', evidence_class='PROVIDER_RETAINED',
            original_night_receipt=captures[session.night_session_business_date][1]['ref'],
            original_day_receipt=captures[session.krx_regular_business_date][1]['ref'])
    return projected


def merge_night_observations(kis, krx):
    """Prefer qualified KIS. Withhold only an independently proved same-contract conflict."""
    result, conflicts = {}, []
    for product in sorted(set(kis) | set(krx)):
        primary, alternate = kis.get(product), krx.get(product)
        if primary is None or alternate is None:
            result[product] = primary or alternate
            continue
        known = lambda row: {row.get('contract_code'), row.get('contract_isin')} - {None, ''}
        if (primary.get('session_date') == alternate.get('session_date') and known(primary) & known(alternate)
                and primary.get('value') is not None and alternate.get('value') is not None):
            try:
                difference = abs(Decimal(str(primary['value'])) - Decimal(str(alternate['value'])))
            except InvalidOperation:
                difference = None
            if difference is not None and difference >= PRODUCT_METADATA[product].tick:
                conflicts.append(dict(product=product, status='PROVIDER_CLOSE_CONFLICT',
                    session_date=primary['session_date'], kis_close=primary['value'], krx_close=alternate['value'],
                    identities=sorted(known(primary) & known(alternate)),
                    kis_source_sha256=primary.get('night_source_payload_sha256'),
                    krx_source_sha256=alternate.get('night_source_payload_sha256')))
                continue
        result[product] = primary
    return result, conflicts


def retain_krx_night_partition(directory, target, raw, receipt, *, session, cutoff):
    _krx_payload(raw, receipt, target, session, cutoff)
    body, meta = _krx_paths(directory, target)
    if not body.exists():
        durable_bytes(body, raw, exclusive=True)
    if body.read_bytes() == raw and not meta.exists():
        durable_json(meta, receipt, exclusive=True)


def krx_same_contract_day_references(captures, session, contract_rows, evidence, cutoff):
    """Use a retained KRX DAY row only when its exact standard code agrees."""
    target = session.krx_regular_business_date
    if target not in captures:
        return {}
    raw, receipt = captures[target]
    payload = _krx_payload(raw, receipt, target, session, cutoff)
    references = {}
    for product, contract in contract_rows.items():
        candidates = [(source, line) for source in _rows(payload) if (line := _parse_row(source)) is not None
            and line.product == product and line.session == 'regular' and line.contract_code == contract.isin]
        if len(candidates) == 1:
            source, line = candidates[0]
            references[product] = dict(kind='DAY_CLOSE', status='QUALIFIED', source_session='DAY', provider=KRX_PROVIDER,
                product=product, contract_code=contract.code, isin=contract.isin, date=target.isoformat(),
                price=line.close, source_ref=receipt['ref'], source_sha256=receipt['artifact_sha256'],
                evidence=evidence, received_at=receipt['received_at'], raw=source)
    return references


class _CountedNightRequest(httpx.AsyncBaseTransport):
    def __init__(self, inner, ledger, plan, logical, provider, guard, deadline):
        self.inner, self.ledger, self.plan, self.logical, self.provider, self.guard = inner, ledger, plan, logical, provider, guard
        self.deadline = deadline

    async def handle_async_request(self, request):
        from app.services.campaign_runtime_cap import RuntimeCap, optional_regular_night_result, reserve_request
        self.guard()
        ledger, plan = self.ledger, self.plan
        runtime = RuntimeCap(ledger.worker_binding())
        state = runtime.state()
        if self.provider in state['stopped_providers']:
            raise httpx.TransportError('optional_night_provider_stopped')
        key = ledger.before_http(market=plan.market, provider=self.provider, logical_id=self.logical,
                                 plan_sha256=plan.plan_sha256)
        try:
            physical = reserve_request(runtime, request, provider=self.provider, market=plan.market, subject='*',
                phase='SOURCE', owner='RegularKisNightSource', optional_regular_kis_night=self.logical)
        except BaseException:
            ledger.result(key, ok=False)
            raise
        try:
            runtime.dispatched(physical)
            response = await self.inner.handle_async_request(request)
        except BaseException as exc:
            timed_out = isinstance(exc, asyncio.CancelledError) and self.deadline.expired()
            runtime.finish(physical, error=TimeoutError() if timed_out else exc)
            attempt = runtime.state()['attempts'][physical]
            optional = optional_regular_night_result(attempt, ledger.identity)
            ledger.result(key, ok=False, **({'optional_unavailable': physical} if optional else {}))
            raise
        runtime.finish(physical, status=response.status_code)
        attempt = runtime.state()['attempts'][physical]
        optional = optional_regular_night_result(attempt, ledger.identity)
        ledger.result(key, ok=not optional, **({'optional_unavailable': physical} if optional else {}))
        return response


async def collect_regular_night(*, plan, settings, ledger, root, inner, guard, cutoff, clock=None):
    """Use one optional branch of the existing regular Source and shared physical journal."""
    value = plan.kis_night_rest
    chart = NightPlan.from_wire(value['chart'])
    slots = regular_night_slots(value, at=plan.frozen_at)
    cache = plain_path(Path(value['cache_directory']))
    destination = plain_path(Path(root) / 'kis-night-rest')
    clock = clock or (lambda: datetime.now(timezone.utc))

    async def send(request, *, logical, provider):
        if slots.get(logical) != provider:
            raise ValueError('regular_kis_night_unplanned_request')
        remaining = (cutoff - clock()).total_seconds() - 2
        if remaining <= 0:
            return None
        deadline = asyncio.timeout(min(8, remaining))
        counted = _CountedNightRequest(inner, ledger, plan, logical, provider, guard, deadline)
        async with deadline:
            async with httpx.AsyncClient(transport=counted, follow_redirects=False) as client:
                return await execute_kis_night_request(client, request, clock)

    async def kis_execute(request):
        return await send(request, logical='kis-night:' + request.slot, provider=KIS_PROVIDER)

    captures, fallback_attempts = {}, []
    for label, pin in value['retained_krx'].items():
        target = date.fromisoformat(label)
        try:
            raw, receipt = read_retained_krx_night_partition(cache, target, chart.as_of, chart.session)
        except (ValueError, OSError):
            continue
        if digest(receipt) == pin:
            captures[target] = raw, receipt
    result = await collect_kis_night(chart, execute=kis_execute, cache_directory=cache,
        settings=settings, clock=clock, cutoff=cutoff,
        day_references=krx_same_contract_day_references(captures, chart.session,
            original_contracts_for_plan(chart, cache), chart.evidence, chart.as_of) if captures else None)
    admitted = copy_kis_night_admissions(result, cache, destination)
    if set(result['observations']) != set(PRODUCT_METADATA):
        for label in value['krx_slots']:
            if clock() > cutoff:
                break
            request = NightRequest('master', 'GET', KRX_FUTURES_DAILY_URL,
                params={'basDd': label.replace('-', '')}, headers={'AUTH_KEY': settings.krx_open_api_key,
                'User-Agent': USER_AGENT, 'accept-encoding': 'identity'})
            try:
                response = await send(request, logical='kis-night-krx:' + label, provider=KRX_PROVIDER)
            except TimeoutError:
                fallback_attempts.append(dict(provider=KRX_PROVIDER, ref=f'krx-{label}.json', status='TIMEOUT'))
                continue
            if response is None:
                break
            row = dict(provider=KRX_PROVIDER, http_status=response.status, requested_date=label,
                requested_at=response.sent_at.isoformat(), received_at=response.received_at.isoformat(),
                ref=f'krx-{label}.json', artifact_sha256=sha256_bytes(response.body) if response.body else None)
            fallback_attempts.append(row)
            if response.status in {401, 403, 429}:
                break
            if response.status != 200 or not response.body:
                continue
            if settings.krx_open_api_key.encode() in response.body:
                row['artifact_sha256'] = None
                row['status'] = 'PRIVATE_RESPONSE_REJECTED'
                continue
            target = date.fromisoformat(label)
            try:
                _krx_payload(response.body, row, target, chart.session, cutoff)
            except (ValueError, OSError):
                continue
            captures[target] = response.body, row
            try:
                retain_krx_night_partition(cache, target, response.body, row, session=chart.session, cutoff=cutoff)
            except OSError:
                pass  # The current admission still uses its separately sealed generation bytes.
    for target, (raw, receipt) in captures.items():
        path, meta = _krx_paths(destination, target)
        durable_bytes(path, raw, exclusive=True)
        durable_json(meta, receipt, exclusive=True)
    return _project_value(result, captures, chart, cutoff, admitted, fallback_attempts, destination)


def _project_value(result, captures, chart, cutoff, admitted, fallback_attempts, originals):
    from app.services.kis_night_collection import original_contracts_for_admission
    from app.services.kis_night_rest import build_kis_observation
    krx = project_krx_fallback(captures, chart.session, cutoff)
    kis = result['observations']
    if any(kis) and captures:
        contracts = original_contracts_for_admission(result, originals, session=chart.session, cutoff=cutoff)
        for product, day in krx_same_contract_day_references(captures, chart.session, contracts, chart.evidence, cutoff).items():
            if product in kis:
                kis[product] = build_kis_observation(contracts[product], chart.session,
                    kis[product]['night_periods'], day_reference=day)
    chosen, conflicts = merge_night_observations(kis, krx)
    return dict(kis_night_rest=True, provider=KIS_PROVIDER, cutoff=cutoff.isoformat(),
        observations=[chosen[product] for product in sorted(chosen)],
        coverage=result['coverage'], conflicts=conflicts, admissions=result['admissions'],
        attempts=result['attempts'], krx_attempts=fallback_attempts, copied_original_admission=admitted,
        original_krx_receipts=[receipt for _, receipt in captures.values()])


def replay_regular_night(*, root, plan_value, value, observed_at, run_id, acquisition_id,
                         expected_value_sha256, policy, run_started_at, acquisition_cutoff):
    """Reparse copied originals from the sealed generation; never reopen mutable cache."""
    from app.services.kis_night_collection import replay_kis_night_admissions
    policy.require('kis')
    if value['original_krx_receipts']:
        policy.require(KRX_PROVIDER)
    cutoff = datetime.fromisoformat(value['cutoff'])
    chart = NightPlan.from_wire(plan_value['chart'])
    if not (chart.as_of == observed_at == run_started_at <= cutoff and value['kis_night_rest'] is True):
        raise ValueError('regular_kis_night_replay_clock_mismatch')
    destination = Path(root) / 'kis-night-rest'
    result, copied = replay_kis_night_admissions(destination, chart, cutoff=cutoff,
        admission_sha256=value['copied_original_admission']['sha256'])
    captures = {}
    for receipt in value['original_krx_receipts']:
        target = date.fromisoformat(receipt.get('requested_date') or receipt['ref'].removeprefix('krx-').removesuffix('.json'))
        raw, retained = read_retained_krx_night_partition(destination, target, min(cutoff, acquisition_cutoff), chart.session)
        if receipt != retained:
            raise ValueError('regular_kis_night_krx_receipt_drift')
        captures[target] = raw, receipt
    resolved = _project_value(result, captures, chart, cutoff, copied, value['krx_attempts'], destination)
    if digest(resolved) != digest(value) or digest(value) != expected_value_sha256:
        raise ValueError('regular_kis_night_raw_value_mismatch')
    for row in result['admissions']:
        if datetime.fromisoformat(row['received_at']) > acquisition_cutoff:
            raise ValueError('regular_kis_night_source_received_after_completion')
    source_hashes = {row['body_path']: row['raw_sha256'] for row in result['admissions']}
    source_hashes.update({receipt['ref']: receipt['artifact_sha256'] for _, receipt in captures.values()})
    return dict(value=resolved, value_sha256=expected_value_sha256,
        original_receipts=[*result['admissions'], *value['original_krx_receipts']],
        source_hashes=source_hashes, original_run_id=run_id, original_acquisition_id=acquisition_id,
        observed_at=observed_at.isoformat(), network_calls=0)
