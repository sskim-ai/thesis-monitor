"""Bounded KIS REST attempts and replay of the original local custody."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import stat

import httpx

from app.services.night_futures_product_scope import PRODUCT_METADATA
from app.services.night_futures_session_mapping_service import (
    NightFuturesSessionMapping,
    map_latest_completed_kis_night_session,
)
from app.services.research_artifact_budget import ArtifactCapacityError, active_budget, plain_path
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded


KIS_ORIGIN = 'https://openapi.koreainvestment.com:9443'
KIS_AUTH_PATH = '/oauth2/tokenP'
KIS_QUOTE_PATH = '/uapi/domestic-futureoption/v1/quotations/inquire-daily-fuopchartprice'
KIS_MASTER_URL = 'https://new.real.download.dws.co.kr/common/master/fo_idx_code_mts.mst.zip'
KIS_TR_ID = 'FHKIF03020100'
KIS_MIN_SPACING_SECONDS = 1.101
PLAN_CONTRACT = 'kis-kr-night-rest-plan-v2'
LEGACY_PLAN_CONTRACT = 'kis-kr-night-rest-plan-v1'
RECEIPT_CONTRACT = 'kis-kr-night-rest-original-v1'
DISPATCH_ACCOUNTING = 'KIS_NIGHT_PHYSICAL_DISPATCH_V1'
PROVIDER_STOP_STATUSES = frozenset({401, 403, 429})
NOT_DISPATCHED_PROVIDER_STOP = 'NOT_DISPATCHED_PROVIDER_STOP'
NOT_DISPATCHED_DEADLINE = 'NOT_DISPATCHED_DEADLINE'
NOT_DISPATCHED_APPROVAL_DENIED = 'NOT_DISPATCHED_APPROVAL_DENIED'
RECEIPT_NAME = re.compile(r'receipt-[0-9]{20}-[a-f0-9]{64}\.json')
PERIOD_LOOKBACK = {'D': 21, 'W': 100, 'M': 460}
LEGACY_PERIOD_ORDER = ('D', 'DAY', 'W', 'M')
EVIDENCE = ('PROVIDER_RETAINED', 'SYNTHETIC')


@dataclass(frozen=True)
class NightRequest:
    slot: str
    method: str
    url: str
    params: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    json_body: dict[str, str] | None = field(default=None, repr=False)
    contract_pin: dict | None = None

    def public(self):
        return dict(slot=self.slot, method=self.method, url=self.url, params=self.params,
                    tr_id=KIS_TR_ID if ':' in self.slot else None, instrument=self.contract_pin)


@dataclass(frozen=True)
class NightResponse:
    status: int | None
    body: bytes | None = field(repr=False)
    sent_at: datetime
    received_at: datetime
    source_ref: dict | None = None
    error: str | None = None


@dataclass(frozen=True)
class NightNotDispatched:
    reason: str


class NightDispatchDenied(Exception):
    """The local transport gate refused the request before wire dispatch."""


class KisNightCustodyError(RuntimeError):
    """A local KIS artifact failure must stop dispatch and stay out of provider coverage."""

    def __init__(self, code, role, *, classification='INTEGRITY', cause=None):
        super().__init__(code)
        self.receipt = dict(code=code, classification=classification, artifact_role=role)
        if isinstance(cause, OSError) and type(cause.errno) is int:
            self.receipt['errno'] = cause.errno
        if isinstance(cause, ArtifactCapacityError):
            self.receipt['capacity_code'] = cause.receipt['code']

    def record_dispatches(self, attempts):
        self.receipt.update(physical_http=len(attempts), physical_slots=[row['slot'] for row in attempts])


def record_kis_night_custody_failure(path, error):
    try:
        durable_json(plain_path(path), error.receipt, exclusive=True)
    except (OSError, ValueError):
        pass  # The original failure remains authoritative if this volume cannot write.


def _custody_path(path, role):
    try:
        return plain_path(path)
    except (ValueError, OSError) as exc:
        raise KisNightCustodyError('KIS_NIGHT_ARTIFACT_PATH_UNSAFE', role, cause=exc) from exc


def _directory(path, role):
    path = _custody_path(path, role)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise KisNightCustodyError('KIS_NIGHT_DIRECTORY_READ_FAILED', role,
                                   classification='STORAGE', cause=exc) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise KisNightCustodyError('KIS_NIGHT_ARTIFACT_DIRECTORY_REQUIRED', role)
    return path


def kis_night_artifact_roots(roots, cache):
    """Add only the dedicated cache. An ancestor or result/scratch area cannot become a cache."""
    roots = {plain_path(path): role for path, role in roots.items()}
    if cache is not None:
        cache = _directory(cache, 'CACHE_ROOT')
        if any(cache.is_relative_to(root) or root.is_relative_to(cache) for root in roots):
            raise KisNightCustodyError('KIS_NIGHT_CACHE_ROOT_OVERLAP', 'CACHE_ROOT')
        roots[cache] = 'source'
    return roots


def require_kis_night_cache_budget(cache):
    budget = active_budget()
    if budget is None or cache is None:
        return
    if budget.roots.get(cache) != 'source':
        raise KisNightCustodyError('KIS_NIGHT_CACHE_ROOT_NOT_DECLARED', 'CACHE_ROOT')
    try:
        budget.check(path=cache, role='source')
    except (OSError, ArtifactCapacityError) as exc:
        raise KisNightCustodyError('KIS_NIGHT_CACHE_BUDGET_FAILED', 'CACHE_ROOT',
                                   classification='STORAGE', cause=exc) from exc
    except ValueError as exc:
        raise KisNightCustodyError('KIS_NIGHT_CACHE_BUDGET_INTEGRITY', 'CACHE_ROOT', cause=exc) from exc


class _NightDispatch:
    def __init__(self, clock):
        self.clock = clock
        self.sent_at = None


_DISPATCH_EXTENSION = 'kis_night_physical_dispatch'


def record_night_dispatch(request, *, before_send=None):
    dispatch = request.extensions.pop(_DISPATCH_EXTENSION, None)
    if not isinstance(dispatch, _NightDispatch) or dispatch.sent_at is not None:
        raise ValueError('KIS_NIGHT_INVALID_DISPATCH_BOUNDARY')
    sent = _clock(dispatch.clock())
    if before_send is not None:
        before_send()
    dispatch.sent_at = sent


class NightDispatchTransport(httpx.AsyncBaseTransport):
    """Mark the opening request at the same transport boundary as regular Source."""

    def __init__(self, inner=None):
        self.inner = inner if inner is not None else httpx.AsyncHTTPTransport(retries=0)
        self.owns_inner = inner is None

    async def handle_async_request(self, request):
        record_night_dispatch(request)
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        if self.owns_inner:
            await self.inner.aclose()


@dataclass(frozen=True)
class NightPlan:
    as_of: datetime
    session: NightFuturesSessionMapping | None
    slots: tuple[str, ...]
    cache_keys: dict[str, str]
    evidence: str = 'PROVIDER_RETAINED'
    legacy: bool = False

    def to_wire(self):
        return dict(contract=LEGACY_PLAN_CONTRACT if self.legacy else PLAN_CONTRACT, as_of=self.as_of.isoformat(),
                    start_date=self.session.ui_session_start_date.isoformat() if self.session else None,
                    end_date=self.session.night_session_business_date.isoformat() if self.session else None,
                    slots=list(self.slots), cache_keys=dict(self.cache_keys), evidence=self.evidence)

    @classmethod
    def from_wire(cls, value):
        as_of = _clock(value['as_of'])
        session = map_latest_completed_kis_night_session(as_of)
        legacy = value.get('contract') == LEGACY_PLAN_CONTRACT
        known = ('master', 'auth', *_quote_slots(legacy=legacy))
        slots = tuple(value['slots'])
        cache_keys = value['cache_keys']
        if (not isinstance(cache_keys, dict) or set(cache_keys) - set(known)
                or 'auth' in cache_keys or set(cache_keys).intersection(slots)
                or slots != tuple(slot for slot in known if slot in slots)
                or any(not _valid_receipt_path(path) for path in cache_keys.values())
                or value['evidence'] not in EVIDENCE or (not session and (slots or cache_keys))):
            raise ValueError('KIS_NIGHT_PLAN_INVALID')
        result = cls(as_of, session, slots, cache_keys, value['evidence'], legacy=legacy)
        if result.to_wire() != value:
            raise ValueError('KIS_NIGHT_PLAN_CHANGED')
        return result


@dataclass
class KisNightTokenStore:
    """Process-local only. A token with an unproved expiry is never reused."""

    binding: str | None = field(default=None, repr=False)
    value: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None

    def valid(self, credential, now):
        if (credential and self.binding == digest(credential) and self.expires_at
                and _clock(now) + timedelta(seconds=30) < self.expires_at):
            return self.value
        return None

    def remember(self, token, credential, payload, received_at):
        timeout = payload.get('expires_in')
        if isinstance(timeout, str) and timeout.isdecimal():
            timeout = int(timeout)
        if type(timeout) is int and 30 < timeout <= 86400:
            self.binding = digest(credential)
            self.value = token
            self.expires_at = received_at + timedelta(seconds=timeout)


def _clock(value):
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.utcoffset() is None:
        raise ValueError('KIS_NIGHT_TIMEZONE_REQUIRED')
    return parsed


def _credentials(settings):
    if settings is None:
        return None
    key = getattr(settings, 'kis_app_key', None)
    primary = getattr(settings, 'kis_app_secret', None)
    alternative = getattr(settings, 'kis_secret_app_key', None)
    if primary and alternative and primary.get_secret_value() != alternative.get_secret_value():
        return None
    secret = primary or alternative
    if key and secret and key.get_secret_value().strip() and secret.get_secret_value().strip():
        return key.get_secret_value(), secret.get_secret_value()
    return None


def kis_night_cache_path(run_roots, settings=None):
    configured = getattr(settings, 'kis_kr_night_cache_dir', None)
    kr_root = run_roots.get('kr')
    if configured:
        directory = Path(configured)
        if not directory.is_absolute():
            raise KisNightCustodyError('KIS_NIGHT_CACHE_PATH_ABSOLUTE_REQUIRED', 'CACHE_ROOT')
        if directory == Path.home() or directory.parent == directory or (
                kr_root is not None and Path(kr_root).absolute().is_relative_to(directory)):
            raise KisNightCustodyError('KIS_NIGHT_CACHE_ROOT_OVERLAP', 'CACHE_ROOT')
        return _directory(directory, 'CACHE_ROOT')
    return _directory(Path(kr_root) / 'kis-night-cache', 'CACHE_ROOT') if kr_root else None


def _quote_slots(*, legacy=False):
    periods = LEGACY_PERIOD_ORDER if legacy else PERIOD_LOOKBACK
    return tuple(f'{product}:{kind}' for kind in periods for product in PRODUCT_METADATA)


def _master_request():
    return NightRequest('master', 'GET', KIS_MASTER_URL, headers={'accept-encoding': 'identity'})


def _auth_request(credentials):
    return NightRequest('auth', 'POST', KIS_ORIGIN + KIS_AUTH_PATH,
                        headers={'accept': 'application/json', 'accept-encoding': 'identity'},
                        json_body=dict(grant_type='client_credentials', appkey=credentials[0], appsecret=credentials[1]))


def _quote_request(slot, session, contract, *, credentials=None, token=None):
    kind = slot.partition(':')[2]
    # CM ends at the session end date and returns a start-date bar. F exists
    # here only to compare already archived legacy request receipts on replay.
    last = session.ui_session_start_date if kind == 'DAY' else session.night_session_business_date
    first = last if kind == 'DAY' else last - timedelta(days=PERIOD_LOOKBACK[kind])
    params = dict(FID_COND_MRKT_DIV_CODE='F' if kind == 'DAY' else 'CM',
                  FID_INPUT_ISCD=contract.code, FID_INPUT_DATE_1=first.strftime('%Y%m%d'),
                  FID_INPUT_DATE_2=last.strftime('%Y%m%d'), FID_PERIOD_DIV_CODE='D' if kind == 'DAY' else kind)
    headers = {'tr_id': KIS_TR_ID, 'custtype': 'P', 'accept': 'application/json', 'accept-encoding': 'identity'}
    if credentials and token:
        headers.update(authorization='Bearer ' + token, appkey=credentials[0], appsecret=credentials[1])
    pin = dict(product=contract.product, code=contract.code, isin=contract.isin, maturity=contract.maturity,
               master_sha256=contract.master_sha256, master_line=contract.master_line)
    return NightRequest(slot, 'GET', KIS_ORIGIN + KIS_QUOTE_PATH, params, headers, contract_pin=pin)


def _scope(request):
    if request.slot == 'master':
        return 'master'
    return 'quotes/' + digest(request.public())


def _valid_receipt_path(value):
    if not isinstance(value, str):
        return False
    keys = Path(value).parts
    return bool(keys and RECEIPT_NAME.fullmatch(keys[-1]) and (
        len(keys) == 2 and keys[0] == 'master' or
        len(keys) == 3 and keys[0] == 'quotes' and re.fullmatch('[a-f0-9]{64}', keys[1])
    ) and Path(value).as_posix() == value)


def _original(cache_directory, relative, *, cutoff, request=None, allow_ineligible=False,
              include_receipt_bytes=False):
    if cache_directory is None or not _valid_receipt_path(relative):
        raise KisNightCustodyError('KIS_NIGHT_ORIGINAL_PATH_INVALID', 'CACHE_RECEIPT')
    path = _custody_path(Path(cache_directory) / relative, 'CACHE_RECEIPT')
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 16384:
            raise KisNightCustodyError('KIS_NIGHT_RECEIPT_UNAVAILABLE', 'CACHE_RECEIPT')
        receipt_bytes = path.read_bytes()
        receipt = json.loads(receipt_bytes)
        sha = digest(receipt)
        sent, received = _clock(receipt['sent_at']), _clock(receipt['received_at'])
        expected_scope = 'master' if receipt['request']['slot'] == 'master' else 'quotes/' + digest(receipt['request'])
        status = receipt['http_status']
        bound = (receipt['contract'] == RECEIPT_CONTRACT and receipt['provider'] == 'KIS'
                 and receipt['evidence'] in EVIDENCE and path.name == f'receipt-{_receipt_stamp(received)}-{sha}.json'
                 and Path(relative).parent.as_posix() == expected_scope and sent <= received
                 and (request is None or receipt['request'] == request.public()))
        raw_sha = receipt['raw_sha256']
        limit = _body_limit(receipt['request']['slot'])
        size = receipt['raw_bytes']
    except OSError as exc:
        raise KisNightCustodyError('KIS_NIGHT_RECEIPT_READ_FAILED', 'CACHE_RECEIPT',
                                   classification='STORAGE', cause=exc) from exc
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
        raise KisNightCustodyError('KIS_NIGHT_RECEIPT_BINDING_INVALID', 'CACHE_RECEIPT') from exc
    if not bound:
        raise KisNightCustodyError('KIS_NIGHT_RECEIPT_BINDING_INVALID', 'CACHE_RECEIPT')
    if not allow_ineligible and (received > cutoff or status != 200):
        raise ValueError('KIS_NIGHT_RECEIPT_NOT_ELIGIBLE')
    if not isinstance(raw_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', raw_sha) or type(size) is not int or not 0 < size <= limit:
        raise KisNightCustodyError('KIS_NIGHT_RECEIPT_BODY_INVALID', 'CACHE_RECEIPT')
    body_path = _custody_path(path.parent / ('body-' + raw_sha + '.bin'), 'CACHE_BODY')
    try:
        info = body_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise KisNightCustodyError('KIS_NIGHT_RAW_LENGTH_CHANGED', 'CACHE_BODY')
        raw = body_path.read_bytes()
    except OSError as exc:
        raise KisNightCustodyError('KIS_NIGHT_BODY_READ_FAILED', 'CACHE_BODY',
                                   classification='STORAGE', cause=exc) from exc
    if sha256_bytes(raw) != raw_sha:
        raise KisNightCustodyError('KIS_NIGHT_RAW_HASH_CHANGED', 'CACHE_BODY')
    return (receipt, raw, receipt_bytes) if include_receipt_bytes else (receipt, raw)


def _reference(relative, receipt):
    folder = Path(relative).parent
    return dict(receipt_path=relative, receipt_sha256=digest(receipt),
                body_path=(folder / ('body-' + receipt['raw_sha256'] + '.bin')).as_posix(),
                raw_sha256=receipt['raw_sha256'], sent_at=receipt['sent_at'], received_at=receipt['received_at'])


def _candidate_paths(cache_directory, request):
    if cache_directory is None:
        return ()
    directory = _directory(Path(cache_directory) / _scope(request), 'CACHE_RECEIPT')
    try:
        return sorted((p.relative_to(cache_directory).as_posix() for p in directory.iterdir()
                       if RECEIPT_NAME.fullmatch(p.name)), reverse=True)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise KisNightCustodyError('KIS_NIGHT_DIRECTORY_READ_FAILED', 'CACHE_RECEIPT',
                                   classification='STORAGE', cause=exc) from exc


def _parse_payload(raw):
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError('KIS_NIGHT_RESPONSE_JSON_INVALID') from exc
    if not isinstance(payload, dict):
        raise ValueError('KIS_NIGHT_RESPONSE_JSON_INVALID')
    return payload


def _contracts(receipt, raw, session, cutoff):
    from app.services.kis_night_rest import select_kis_contracts
    return select_kis_contracts(raw, received_at=receipt['received_at'], session=session, cutoff=cutoff)


def _day_candidate(payload, contract, session):
    header = payload.get('output1')
    rows = payload.get('output2')
    expected = session.regular_reference_date.strftime('%Y%m%d')
    if (not isinstance(header, dict) or header.get('futs_shrn_iscd') != contract.code
            or any(header.get(key) not in (None, '', contract.isin) for key in ('isin', 'stnd_iscd'))
            or not isinstance(rows, list) or not 1 <= len(rows) <= 100):
        raise ValueError('KIS_DAY_CANDIDATE_CONTRACT_OR_SHAPE_INVALID')
    matches = [row for row in rows if isinstance(row, dict) and
               {str(row[k]) for k in ('stck_bsop_date', 'futs_bsop_date', 'bsop_date')
                if row.get(k) not in (None, '')} == {expected}]
    if len(matches) != 1:
        raise ValueError('KIS_DAY_CANDIDATE_DATE_UNAVAILABLE')


def _normalize(request, receipt, raw, contract, session, cutoff, relative, *, legacy=False):
    from app.services.kis_night_rest import normalize_kis_period

    kind = request.slot.partition(':')[2]
    payload = _parse_payload(raw)
    if str(payload.get('rt_cd')) != '0':
        raise ValueError('KIS_NIGHT_PROVIDER_ERROR')
    if kind == 'DAY':
        _day_candidate(payload, contract, session)
        return dict(status='KIS_DAY_SESSION_MEANING_UNVERIFIED', source_ref=relative)
    return normalize_kis_period(payload, contract=contract, period=kind, session=session,
                                sent_at=receipt['sent_at'], received_at=receipt['received_at'], cutoff=cutoff,
                                source_sha256=receipt['raw_sha256'], source_ref=relative, evidence=receipt['evidence'],
                                legacy=legacy)


def _find(cache_directory, request, cutoff, evidence, accept):
    for relative in _candidate_paths(cache_directory, request)[:32]:
        try:
            receipt, raw = _original(cache_directory, relative, cutoff=cutoff, request=request)
            if receipt['evidence'] == evidence:
                selected = accept(receipt, raw, relative)
                if selected:
                    return relative, selected
        except ValueError:
            continue
    return None, None


def prepare_kis_night(*, as_of, cache_directory, settings=None,
                      token_store=None, evidence='PROVIDER_RETAINED', network_allowed=True,
                      master_reuse_until=None):
    """Freeze slots after checking, and pinning, the eligible original files.

    The optional horizon applies when quotes need network collection. Complete
    cache plans retain as_of admission; callers opting in must collect that
    cache-only path at as_of, as the opening collector already does.
    """

    as_of = _clock(as_of)
    master_until = _clock(master_reuse_until) if master_reuse_until is not None else as_of
    if master_until < as_of:
        raise ValueError('KIS_NIGHT_CUTOFF_BEFORE_PLAN')
    if evidence not in EVIDENCE:
        raise ValueError('KIS_NIGHT_EVIDENCE_CLASS_INVALID')
    target = map_latest_completed_kis_night_session(as_of)
    if target is None:
        return NightPlan(as_of, None, (), {}, evidence)
    def cached_plan(master_cutoff):
        # The receipt fence and session/quote clocks remain as_of. Only master
        # lifetime is checked through the caller's already established cutoff.
        cached, contracts = _find(cache_directory, _master_request(), as_of, evidence,
            lambda receipt, raw, _: _contracts(receipt, raw, target, master_cutoff))
        cache_keys = {'master': cached} if cached else {}
        missing = []
        for slot in _quote_slots():
            product = slot.partition(':')[0]
            if cached and product not in contracts:
                continue
            if cached:
                contract = contracts[product]
                request = _quote_request(slot, target, contract)
                found, _ = _find(cache_directory, request, as_of, evidence,
                    lambda receipt, raw, relative: _normalize(
                        request, receipt, raw, contract, target, as_of, relative))
                if found:
                    cache_keys[slot] = found
                    continue
            if network_allowed and cache_directory is not None:
                missing.append(slot)
        return cached, cache_keys, missing

    cached, cache_keys, missing = cached_plan(as_of)
    if missing and cached and master_until != as_of:
        # Opening's complete cache has no send and collects at as_of. For a
        # network plan, reselect before freezing slots; a refreshed master may
        # roll the contract, so old quote pins must not follow it implicitly.
        cached, cache_keys, missing = cached_plan(master_until)
    if missing and (not token_store or not token_store.valid(_credentials(settings), as_of)):
        missing.insert(0, 'auth')
    if missing and not cached:
        missing.insert(0, 'master')
    return NightPlan(as_of, target, tuple(missing), cache_keys, evidence)


def original_contracts_for_plan(plan, cache_directory):
    relative = plan.cache_keys.get('master')
    if not relative:
        return {}
    receipt, body = _original(cache_directory, relative, cutoff=plan.as_of, request=_master_request())
    if receipt['evidence'] != plan.evidence:
        raise ValueError('KIS_NIGHT_EVIDENCE_CLASS_MISMATCH')
    return _contracts(receipt, body, plan.session, plan.as_of)


def _body_limit(slot):
    return 2 * 1024 * 1024 if slot == 'master' else 65536 if slot == 'auth' else 512 * 1024


async def execute_kis_night_request(client, request, clock, *, deadline=None) -> NightResponse | NightNotDispatched:
    """Single bounded TLS request. Callers supply the existing deadline and owner."""
    dispatch = _NightDispatch(clock)
    status = None
    try:
        async with deadline or asyncio.timeout(8.0):
            async with client.stream(request.method, request.url, params=request.params, headers=request.headers,
                                     json=request.json_body, timeout=8.0, follow_redirects=False,
                                     extensions={_DISPATCH_EXTENSION: dispatch}) as response:
                if dispatch.sent_at is None:
                    raise ValueError('KIS_NIGHT_HTTP_RESPONSE_WITHOUT_DISPATCH')
                status = response.status_code
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    return NightResponse(status, None, dispatch.sent_at, _clock(clock()),
                                         error='BODY_ENCODING_UNSUPPORTED')
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > _body_limit(request.slot):
                        return NightResponse(status, None, dispatch.sent_at, _clock(clock()),
                                             error='BODY_SIZE_LIMIT_EXCEEDED')
                    body.extend(chunk)
                return NightResponse(status, bytes(body), dispatch.sent_at, _clock(clock()))
    except NightDispatchDenied as exc:
        if dispatch.sent_at is not None:
            raise ValueError('KIS_NIGHT_DENIAL_AFTER_DISPATCH') from exc
        return NightNotDispatched(str(exc))
    except (TimeoutError, httpx.TimeoutException):
        if dispatch.sent_at is None:
            return NightNotDispatched(NOT_DISPATCHED_DEADLINE)
        return NightResponse(status, None, dispatch.sent_at, _clock(clock()), error='TIMEOUT')
    except httpx.HTTPError:
        if dispatch.sent_at is None:
            raise
        return NightResponse(status, None, dispatch.sent_at, _clock(clock()), error='TRANSPORT_FAILURE')


def _receipt_stamp(value):
    return value.astimezone(timezone.utc).strftime('%Y%m%d%H%M%S%f')


def _immutable(path, content, *, role):
    path = _custody_path(path, role)
    try:
        try:
            durable_bytes(path, content, exclusive=True)
        except FileExistsError:
            if _custody_path(path, role).read_bytes() != content:
                raise KisNightCustodyError('KIS_NIGHT_IMMUTABLE_ARTIFACT_CONFLICT', role) from None
    except (OSError, ArtifactCapacityError) as exc:
        raise KisNightCustodyError('KIS_NIGHT_ARTIFACT_WRITE_FAILED', role,
                                   classification='STORAGE', cause=exc) from exc
    except ValueError as exc:
        raise KisNightCustodyError('KIS_NIGHT_ARTIFACT_WRITE_INTEGRITY', role, cause=exc) from exc


def _safe_transport_reference(value):
    if not isinstance(value, dict):
        return None
    sha, path = value.get('receipt_sha256'), value.get('receipt_path')
    if (isinstance(sha, str) and re.fullmatch('[a-f0-9]{64}', sha)
            and isinstance(path, str) and re.fullmatch('[A-Za-z0-9_./-]{1,240}', path)
            and not path.startswith('/') and '..' not in Path(path).parts):
        return dict(receipt_sha256=sha, receipt_path=path)
    return None


def _retain(cache_directory, request, response, *, evidence, secret_values):
    if cache_directory is None:
        raise KisNightCustodyError('KIS_NIGHT_CUSTODY_NOT_CONFIGURED', 'CACHE_ROOT')
    raw = response.body
    if not isinstance(raw, bytes) or not raw or len(raw) > _body_limit(request.slot):
        raise ValueError('KIS_NIGHT_RESPONSE_BYTES_UNAVAILABLE')
    if request.slot != 'master':
        from scripts.kis_estimate_capability_probe import ProbeStop, scan
        try:
            scan(raw, [value.encode() for value in secret_values if value], auth_fields=True)
        except (ProbeStop, ValueError, RecursionError) as exc:
            raise ValueError('KIS_NIGHT_UNSAFE_RESPONSE') from exc
    sha = sha256_bytes(raw)
    receipt = dict(contract=RECEIPT_CONTRACT, evidence=evidence, provider='KIS', request=request.public(),
                   sent_at=_clock(response.sent_at).isoformat(), received_at=_clock(response.received_at).isoformat(),
                   http_status=response.status, raw_sha256=sha, raw_bytes=len(raw),
                   transport_receipt=_safe_transport_reference(response.source_ref))
    folder = Path(_scope(request))
    basename = 'receipt-' + _receipt_stamp(_clock(response.received_at)) + '-' + digest(receipt) + '.json'
    _immutable(cache_directory / folder / ('body-' + sha + '.bin'), raw, role='CACHE_BODY')
    _immutable(cache_directory / folder / basename, encoded(receipt) + b'\n', role='CACHE_RECEIPT')
    return (folder / basename).as_posix(), receipt


def _error_code(error, fallback):
    value = str(error)
    return value if re.fullmatch(r'[A-Z0-9_]{3,100}', value) else fallback


async def collect_kis_night(plan, *, execute, cache_directory, settings=None, clock, cutoff=None,
                            token_store=None, sleep=asyncio.sleep):
    """Consume only frozen slots. The two products and later periods fail independently."""
    from app.services.kis_night_rest import build_kis_observation, build_kis_period_only

    plan = NightPlan.from_wire(plan.to_wire())
    if plan.legacy:
        raise ValueError('KIS_NIGHT_LEGACY_PLAN_REPLAY_ONLY')
    cutoff = _clock(cutoff) if cutoff is not None else plan.as_of
    if cutoff < plan.as_of:
        raise ValueError('KIS_NIGHT_CUTOFF_BEFORE_PLAN')
    cache_directory = _directory(cache_directory, 'CACHE_ROOT') if cache_directory is not None else None
    if plan.cache_keys or (plan.slots and execute is not None):
        require_kis_night_cache_budget(cache_directory)
    result = dict(plan=plan.to_wire(), cutoff=cutoff.isoformat(), maximum_physical_http=len(plan.slots),
                  physical_accounting=DISPATCH_ACCOUNTING, physical_http=0,
                  admitted_at=None, observations={}, period_only={}, attempts=[], admissions=[], originals=[], coverage={})
    if plan.session is None:
        result['coverage']['session'] = 'KIS_NIGHT_SESSION_UNRESOLVED'
        return result
    from app.services.kis_shared_token import KisSharedTokenStore, expired_response
    credentials = _credentials(settings)
    shared = token_store if isinstance(token_store,KisSharedTokenStore) else None
    token = token_store.valid(credentials, clock()) if token_store is not None and shared is None else None
    stopped = None
    last_sent_at = None
    coverage, attempts = result['coverage'], result['attempts']

    async def obtain(request, accept):
        nonlocal stopped, last_sent_at
        slot = request.slot
        relative = plan.cache_keys.get(slot)
        if relative:
            try:
                receipt, raw = _original(cache_directory, relative, cutoff=plan.as_of, request=request)
                if receipt['evidence'] != plan.evidence:
                    raise ValueError('KIS_NIGHT_EVIDENCE_CLASS_MISMATCH')
                parsed = accept(receipt, raw, relative)
                entry = _reference(relative, receipt)
                result['admissions'].append(dict(slot=slot, mode='REUSED_ORIGINAL', **entry))
                coverage[slot] = 'REUSED_ORIGINAL'
                return parsed
            except ValueError as exc:
                coverage[slot] = _error_code(exc, 'KIS_NIGHT_REUSE_INVALID')
                return None
        if slot not in plan.slots or execute is None:
            coverage[slot] = 'NO_FROZEN_REQUEST'
            return None
        if stopped or _clock(clock()) >= cutoff:
            coverage[slot] = stopped = stopped or NOT_DISPATCHED_DEADLINE
            return None
        started = _clock(clock())
        if last_sent_at is not None:
            earliest = last_sent_at + timedelta(seconds=KIS_MIN_SPACING_SECONDS)
            if earliest >= cutoff:
                coverage[slot] = stopped = NOT_DISPATCHED_DEADLINE
                return None
            if earliest > started and plan.evidence == 'PROVIDER_RETAINED':
                await sleep((earliest - started).total_seconds())
                started = _clock(clock())
                if started >= cutoff or started < earliest:
                    coverage[slot] = stopped = NOT_DISPATCHED_DEADLINE
                    return None
        if shared is not None and slot == 'auth':
            now = _clock(clock())
            delay = shared.delay(credentials,now)
            if now+timedelta(seconds=delay) >= cutoff:
                coverage[slot] = stopped = NOT_DISPATCHED_DEADLINE
                return None
            if delay:
                await sleep(delay)
            now = _clock(clock())
            if now >= cutoff:
                coverage[slot] = stopped = NOT_DISPATCHED_DEADLINE
                return None
            shared.attempt(credentials,now)
        response = await execute(request)
        if shared is not None and slot == 'auth' and not isinstance(response,NightNotDispatched):
            shared.finished(credentials,clock())
        if isinstance(response, NightNotDispatched):
            if response.reason not in {NOT_DISPATCHED_DEADLINE, NOT_DISPATCHED_PROVIDER_STOP,
                                       NOT_DISPATCHED_APPROVAL_DENIED}:
                raise ValueError('KIS_NIGHT_UNRECOGNIZED_DISPATCH_DENIAL')
            coverage[slot] = stopped = response.reason
            return None
        if not isinstance(response, NightResponse):
            raise ValueError('KIS_NIGHT_TYPED_TRANSPORT_RESULT_REQUIRED')
        summary = dict(slot=slot, sent_at=_clock(response.sent_at).isoformat(),
                       received_at=_clock(response.received_at).isoformat(), http_status=response.status,
                       body_status='AUTH_BODY_NOT_RETAINED' if slot == 'auth' else 'BODY_NOT_RECEIVED')
        if response.error:
            summary['transport_error'] = _error_code(response.error, 'TRANSPORT_FAILURE')
        attempts.append(summary)
        result['physical_http'] += 1
        token_expired = shared is not None and slot != 'auth' and expired_response(response.status,response.body)
        if token_expired:
            shared.invalidate(credentials,token)
            stopped = NOT_DISPATCHED_PROVIDER_STOP
        if response.status in PROVIDER_STOP_STATUSES:
            stopped = NOT_DISPATCHED_PROVIDER_STOP
        last_sent_at = _clock(response.sent_at)
        if not plan.as_of <= started <= _clock(response.sent_at) <= _clock(response.received_at):
            coverage[slot] = summary['status'] = 'KIS_NIGHT_ATTEMPT_TIME_INVALID'
            return None
        retained = None
        response_denial = None
        if slot != 'auth' and response.body:
            try:
                relative, receipt = _retain(cache_directory, request, response, evidence=plan.evidence,
                                            secret_values=(*(credentials or ()), token))
                retained = _reference(relative, receipt)
                result['originals'].append(dict(slot=slot, **retained))
                summary.update(retained)
                summary['body_status'] = 'RETAINED'
            except KisNightCustodyError as exc:
                exc.receipt['physical_attempt'] = {key: summary[key] for key in ('slot', 'http_status', 'received_at')}
                exc.record_dispatches(attempts)
                raise
            except ValueError as exc:
                response_denial = _error_code(exc, 'KIS_NIGHT_RESPONSE_INVALID')
                summary['body_status'] = 'PROVIDER_BODY_INELIGIBLE'
        if token_expired:
            reason = 'KIS_NIGHT_TOKEN_EXPIRED'
        elif stopped:
            reason = f'HTTP_{response.status}_PROVIDER_STOP'
        elif _clock(response.received_at) > cutoff:
            reason = 'KIS_NIGHT_RECEIVED_AFTER_CUTOFF'
        elif response.error:
            reason = _error_code(response.error, 'TRANSPORT_FAILURE')
        elif response.status != 200:
            reason = 'HTTP_FAILURE'
        elif slot != 'auth' and not retained:
            reason = response_denial or 'KIS_NIGHT_RESPONSE_BYTES_UNAVAILABLE'
        else:
            try:
                parsed = accept(receipt if retained else None, response.body, relative if retained else None)
            except (ValueError, OSError) as exc:
                reason = _error_code(exc, 'KIS_NIGHT_RESPONSE_INVALID')
            else:
                if retained:
                    result['admissions'].append(dict(slot=slot, mode='NEW_ORIGINAL', **retained))
                coverage[slot] = summary['status'] = ('CAPTURED' if retained else
                    'AUTHENTICATED_PRIVATE_CACHE' if summary.get('token_storage') == 'PRIVATE_LOCAL_CACHE'
                    else 'AUTHENTICATED_MEMORY_ONLY')
                return parsed
        coverage[slot] = summary['status'] = reason
        return None

    available = set(plan.slots) | set(plan.cache_keys)
    if 'master' in plan.slots and not credentials:
        coverage['master'] = 'KIS_NIGHT_CREDENTIALS_UNAVAILABLE'
        contracts = {}
    else:
        contracts = await obtain(_master_request(), lambda receipt, raw, _: _contracts(
            receipt, raw, plan.session, cutoff)) if 'master' in available else None
        contracts = contracts or {}
    if shared is not None and contracts and execute is not None and not stopped:
        token = shared.valid(credentials, max(cutoff, _clock(clock())))
    if contracts and 'auth' in plan.slots and credentials and token:
        coverage['auth'] = 'REUSED_VALID_TOKEN'
    elif contracts and 'auth' in plan.slots and credentials:
        def accept_auth(_, raw, __):
            payload = _parse_payload(raw)
            value = payload.get('access_token')
            if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._~+/-]{8,2048}={0,2}', value)):
                raise ValueError('KIS_NIGHT_AUTH_PROVIDER_ERROR')
            if token_store is not None:
                cached = token_store.remember(value, credentials, payload, _clock(attempts[-1]['received_at']))
                if shared is not None and cached:
                    attempts[-1]['token_storage'] = 'PRIVATE_LOCAL_CACHE'
            return value

        token = await obtain(_auth_request(credentials), accept_auth)
    elif 'auth' in plan.slots:
        coverage['auth'] = stopped or 'KIS_NIGHT_CREDENTIALS_OR_CONTRACTS_UNAVAILABLE'

    periods = {product: {} for product in contracts}
    for slot in _quote_slots():
        product, _, kind = slot.partition(':')
        if stopped and slot in plan.slots:
            coverage[slot] = stopped
            continue
        contract = contracts.get(product)
        if not contract:
            coverage.setdefault(slot, 'KIS_NIGHT_CONTRACT_UNAVAILABLE')
            continue
        if slot not in available:
            continue
        if slot not in plan.cache_keys and not token:
            coverage[slot] = 'KIS_NIGHT_AUTH_UNAVAILABLE'
            continue
        request = _quote_request(slot, plan.session, contract, credentials=credentials, token=token)
        parsed = await obtain(request, lambda receipt, raw, relative: _normalize(
            request, receipt, raw, contract, plan.session, cutoff, relative))
        if parsed is not None:
            periods[product][kind] = parsed
    for product, rows in periods.items():
        if 'D' in rows:
            try:
                result['observations'][product] = build_kis_observation(
                    contracts[product], plan.session, rows)
            except ValueError as exc:
                coverage[f'{product}:D'] = _error_code(exc, 'KIS_NIGHT_OBSERVATION_UNAVAILABLE')
        if product not in result['observations'] and (period_only := build_kis_period_only(
                contracts[product], plan.session, rows)):
            result['period_only'][product] = period_only
    result['admitted_at'] = _clock(clock()).isoformat()
    return result


def copy_kis_night_admissions(result, cache_directory, destination):
    """Copy rather than mint originals. The run admission is separate from receipt time."""
    destination = _directory(destination, 'SOURCE_COPY')
    references = {row['receipt_path']: row for row in (*result['originals'], *result['admissions'])}
    for relative, row in references.items():
        receipt, raw, receipt_bytes = _original(cache_directory, relative, cutoff=None, allow_ineligible=True,
                                                include_receipt_bytes=True)
        expected = _reference(relative, receipt)
        if any(row[key] != value for key, value in expected.items()):
            raise KisNightCustodyError('KIS_NIGHT_EXPORT_ORIGINAL_CHANGED', 'SOURCE_COPY')
        _immutable(destination / expected['body_path'], raw, role='SOURCE_COPY')
        _immutable(destination / relative, receipt_bytes, role='SOURCE_COPY')
    receipt = {key: result[key] for key in (
        'plan', 'cutoff', 'admitted_at', 'admissions', 'originals', 'attempts', 'coverage', 'physical_http',
        'maximum_physical_http')}
    if 'physical_accounting' in result:
        receipt['physical_accounting'] = result['physical_accounting']
        try:
            require_dispatch_accounting(receipt)
        except ValueError as exc:
            raise KisNightCustodyError('KIS_NIGHT_PHYSICAL_DISPATCH_ACCOUNTING_MISMATCH', 'SOURCE_COPY') from exc
    _immutable(destination / 'admission.json', encoded(receipt) + b'\n', role='SOURCE_COPY')
    return dict(path='admission.json', sha256=digest(receipt), original_count=len(references))


def original_contracts_for_admission(result, originals, *, session, cutoff):
    matches = [row for row in result['admissions'] if row['slot'] == 'master']
    if len(matches) != 1:
        raise ValueError('KIS_NIGHT_RUN_ADMISSION_MASTER_UNAVAILABLE')
    row = matches[0]
    access, raw = _original(originals, row['receipt_path'], cutoff=cutoff, request=_master_request())
    if any(row[key] != value for key, value in _reference(row['receipt_path'], access).items()):
        raise ValueError('KIS_NIGHT_RUN_ADMISSION_MASTER_CHANGED')
    return _contracts(access, raw, session, cutoff)


def require_dispatch_accounting(receipt):
    total = receipt['physical_http']
    attempts = receipt['attempts']
    slots = [row['slot'] for row in attempts]
    frozen = receipt['plan']['slots']
    if (receipt['physical_accounting'] != DISPATCH_ACCOUNTING or type(total) is not int
            or total != len(set(slots)) or total != len(attempts)
            or receipt['maximum_physical_http'] != len(frozen)
            or slots != [slot for slot in frozen if slot in slots]
            or any(row['status'].startswith('NOT_DISPATCHED_') for row in attempts)):
        raise ValueError('KIS_NIGHT_PHYSICAL_DISPATCH_ACCOUNTING_MISMATCH')
    return total


def replay_kis_night_admissions(directory, chart=None, *, cutoff=None, admission_sha256=None, day_references=None):
    """Replay the original pinned choices in a generation, with no shared-cache scan."""
    from app.services.kis_night_rest import build_kis_observation, build_kis_period_only

    directory = plain_path(directory)
    path = plain_path(directory / 'admission.json')
    if not path.is_file() or path.stat().st_size > 65536:
        raise ValueError('KIS_NIGHT_RUN_ADMISSION_NOT_AVAILABLE')
    receipt = _parse_payload(path.read_bytes())
    receipt_sha = digest(receipt)
    if admission_sha256 is not None and receipt_sha != admission_sha256:
        raise ValueError('KIS_NIGHT_RUN_ADMISSION_HASH_MISMATCH')
    plan = NightPlan.from_wire(receipt['plan'])
    if 'physical_accounting' in receipt:
        require_dispatch_accounting(receipt)
    original_cutoff = _clock(receipt['cutoff'])
    if ((chart is not None and chart.to_wire() != receipt['plan'])
            or (cutoff is not None and cutoff != original_cutoff) or original_cutoff < plan.as_of):
        raise ValueError('KIS_NIGHT_RUN_ADMISSION_PLAN_MISMATCH')
    cutoff = original_cutoff
    references = {}
    for row in receipt['admissions']:
        slot = row['slot']
        if (slot in references or slot not in set(plan.cache_keys) | set(plan.slots)
                or (slot in plan.cache_keys and plan.cache_keys[slot] != row['receipt_path'])
                or (row['mode'] == 'REUSED_ORIGINAL') != (slot in plan.cache_keys)):
            raise ValueError('KIS_NIGHT_RUN_ADMISSION_SLOT_MISMATCH')
        original, raw = _original(directory, row['receipt_path'],
                                  cutoff=plan.as_of if slot in plan.cache_keys else cutoff)
        expected = _reference(row['receipt_path'], original)
        if (original['request']['slot'] != slot or original['evidence'] != plan.evidence
                or any(row[key] != value for key, value in expected.items())):
            raise ValueError('KIS_NIGHT_RUN_ADMISSION_ORIGINAL_MISMATCH')
        references[slot] = row['receipt_path'], original, raw
    contracts = original_contracts_for_admission(
        receipt, directory, session=plan.session, cutoff=cutoff) if 'master' in references else {}
    periods = {product: {} for product in contracts}
    for slot in _quote_slots(legacy=plan.legacy):
        if slot not in references:
            continue
        product, _, kind = slot.partition(':')
        if product not in contracts or (plan.legacy and kind != 'D' and 'D' not in periods[product]):
            raise ValueError('KIS_NIGHT_RUN_ADMISSION_SERIES_MISMATCH')
        relative, original, raw = references[slot]
        request = _quote_request(slot, plan.session, contracts[product])
        if original['request'] != request.public():
            raise ValueError('KIS_NIGHT_RUN_ADMISSION_REQUEST_MISMATCH')
        parsed = _normalize(request, original, raw, contracts[product], plan.session, cutoff, relative,
                            legacy=plan.legacy)
        if kind != 'DAY':
            periods[product][kind] = parsed
    observations = {
        product: build_kis_observation(contracts[product], plan.session, rows,
                                       day_reference=(day_references or {}).get(product), legacy=plan.legacy)
        for product, rows in periods.items() if 'D' in rows
    }
    paths = {row['receipt_path'] for row in (*receipt['originals'], *receipt['admissions'])}
    copied = dict(path='admission.json', sha256=receipt_sha, original_count=len(paths))
    result = dict(receipt, observations=observations)
    if not plan.legacy:
        result['period_only'] = {
            product: standalone for product, rows in periods.items() if product not in observations
            if (standalone := build_kis_period_only(contracts[product], plan.session, rows))
        }
    return result, copied
