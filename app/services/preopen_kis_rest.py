"""One bounded KIS premarket trade-history read per eligible security.

Called only from the existing leased opening collector. This module cannot
issue a token, retry, paginate, place an order, or turn a probe into a quote.
The verified modes attest account-specific endpoint semantics reviewed on Mac;
they are off by default, not an entitlement claim.
"""

import asyncio
from collections import Counter
from datetime import datetime, time
from decimal import Decimal
import json
import re

import httpx

from app.services.kis_night_collection import KIS_MIN_SPACING_SECONDS, _credentials
from app.services.kis_shared_token import ORIGIN, expired_response, shared_store
from app.services.market_session import NEW_YORK, SEOUL
from app.services.preopen_retained_kis import KisOpeningQuote, SYNTHETIC
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest

_PROVIDER = 'kis'
_LIVE = 'PROVIDER_LIVE'
_KR_PATH = '/uapi/domestic-stock/v1/quotations/inquire-time-itemconclusion'
_KR_TR = 'FHPST01060000'
_US_PATH = '/uapi/overseas-price/v1/quotations/inquire-ccnl'
_US_TR = 'HHDFS76200300'
_EXCHANGES = {'NASDAQ': 'NAS', 'NYSE': 'NYS', 'AMEX': 'AMS'}
_PROBES = {'kr': '005930', 'us': 'MU'}
_KR_EXCHANGES = {'KRX', 'KOSPI', 'KOSDAQ'}
_MAX_AGE_SECONDS = 60
_BODY_LIMIT = 256 * 1024
_READ_SECONDS = 5.0
_SHA = re.compile(r'[0-9a-f]{64}')
_NUMBER = re.compile(r'[0-9]{1,16}(?:\.[0-9]{1,8})?')


def _zone(market):
    return SEOUL if market == 'kr' else NEW_YORK


def _in_session(at, session, market):
    local = at.astimezone(_zone(market))
    start, end = ((time(8), time(8, 50)) if market == 'kr' else (time(4), time(9, 30)))
    return local.date() == session and start <= local.time() < end


def _security_type(security):
    """Recognize the owner's existing type vocabulary, without ticker exceptions."""
    value = security.get('security_type')
    if not isinstance(value, str):
        return None
    kind = value.strip().casefold().replace(' ', '_')
    return kind if kind in {'common_stock', 'preferred_stock', 'ads', 'adr', 'depositary_receipt'} else None


def _share_basis_comparable(security):
    """A verified listed-share request and exact canonical common-stock identity
    can align with its own unadjusted completed close even if the optional owner
    share_class label is absent. Depositary units never inherit that authority.
    Preferred shares require an explicit class as well.
    """
    if security.get('adr_identifier') or security.get('adr_ratio'):
        return False
    kind = _security_type(security)
    return (kind == 'common_stock' or
            (kind == 'preferred_stock' and isinstance(security.get('share_class'), str)
             and bool(security['share_class'].strip())))


def _identity(row, market):
    ticker = row.get('ticker')
    security = (row.get('preopen') or {}).get('security') or {}
    fields = ('canonical_company_id', 'canonical_security_id')
    if (not isinstance(ticker, str) or not isinstance(security, dict)
            or ticker != security.get('ticker') or
            not all(isinstance(security.get(k), str) and security[k].strip() for k in fields)
            or security.get('country') != market.upper()
            or _security_type(security) is None):
        return None
    exchange = security.get('exchange')
    if (market == 'kr' and exchange in _KR_EXCHANGES and re.fullmatch(r'[0-9]{6}', ticker)
            and _security_type(security) in {'common_stock', 'preferred_stock'}):
        return security
    if market == 'us' and exchange in _EXCHANGES and re.fullmatch(r'[A-Z0-9.\-]{1,24}', ticker):
        return security
    return None


def _params(security, market, checked):
    ticker = security['ticker']
    if market == 'kr':
        return dict(FID_COND_MRKT_DIV_CODE='NX', FID_INPUT_ISCD=ticker,
                    FID_INPUT_HOUR_1=checked.astimezone(SEOUL).strftime('%H%M%S'))
    return dict(AUTH='', EXCD=_EXCHANGES[security['exchange']], SYMB=ticker, TDAY='1', KEYB='')


def _positive_number(value):
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise ValueError('TRADE_NUMBER_UNVERIFIED')
    number = Decimal(value)
    if number <= 0:
        raise ValueError('TRADE_NUMBER_NONPOSITIVE')
    return number


def _market_marker(settings, market):
    value = getattr(settings, 'kis_opening_rest_kr_market_label' if market == 'kr'
                    else 'kis_opening_rest_us_pre_market_code', None)
    if not isinstance(value, str) or not value.strip() or len(value) > 40 or value != value.strip():
        return None
    if market == 'kr' and value not in {'NXT', '넥스트레이드', '넥스트레이드(NXT)', 'NXT(넥스트레이드)'}:
        return None
    return value


def _retained_body(capture, summary, references):
    # Re-read by pin from the same existing HTTP custody, not an in-memory unbound price.
    attempts = summary['attempts']
    if len(attempts) != 1 or len(references) != 1:
        raise ValueError('KIS_CAPTURE_INCOMPLETE')
    attempt, reference = attempts[0], references[0]
    raw_pin, receipt_pin = attempt.get('raw_sha256'), reference.get('receipt_sha256')
    if (attempt.get('body_status') != 'RETAINED' or attempt.get('receipt_status') != 'RETAINED'
            or not isinstance(raw_pin, str) or not _SHA.fullmatch(raw_pin)
            or not isinstance(receipt_pin, str) or not _SHA.fullmatch(receipt_pin)
            or attempt.get('receipt_sha256') != receipt_pin):
        raise ValueError('KIS_CAPTURE_INCOMPLETE')
    body_path = plain_path(capture.directory / ('body-' + raw_pin + '.bin'))
    receipt_path = plain_path(capture.directory / ('receipt-' + receipt_pin + '.json'))
    if (not body_path.is_file() or not 0 < body_path.stat().st_size <= _BODY_LIMIT
            or not receipt_path.is_file() or not 0 < receipt_path.stat().st_size <= 16_384):
        raise ValueError('KIS_CAPTURE_INCOMPLETE')
    body = body_path.read_bytes()
    receipt = json.loads(receipt_path.read_bytes())
    if (sha256_bytes(body) != raw_pin or len(body) != attempt.get('raw_bytes')
            or digest(receipt) != receipt_pin or receipt.get('raw_sha256') != raw_pin
            or receipt.get('received_at') != attempt.get('received_at')):
        raise ValueError('KIS_CAPTURE_PIN_MISMATCH')
    return body, receipt


def _check_explicit_security(item, security, market):
    # When fields are omitted, use the reviewed exact-symbol request binding.
    for field in ('stck_shrn_iscd', 'symb', 'SYMB'):
        if field in item and item[field] != security['ticker']:
            raise ValueError('KIS_SECURITY_MISMATCH')
    for field in ('excd', 'EXCD'):
        if market == 'us' and field in item and item[field] != _EXCHANGES[security['exchange']]:
            raise ValueError('KIS_SECURITY_MISMATCH')


def _check_explicit_trade_date(item, date_kst, session, market):
    for key in ('stck_bsop_date', 'kymd'):
        if key in item and item[key] != date_kst.strftime('%Y%m%d'):
            raise ValueError('KIS_TRADE_DATE_MISMATCH')
    if market == 'us' and 'xymd' in item and item['xymd'] != session.strftime('%Y%m%d'):
        raise ValueError('KIS_TRADE_DATE_MISMATCH')


def _select_trade(payload, *, market, marker, session, security, checked, received):
    # Official examples: KR current-day time history; US TDAY=1 current-day history.
    # Neither route's row clock is a free-standing dated trade. Verified account
    # qualification MUST show the API binds the requested current-day session,
    # returns unconditional actual trade rows, and uses the documented clock,
    # market marker and unadjusted per-listed-share price (not delayed snapshots).
    if payload.get('rt_cd') != '0':
        raise ValueError('KIS_PROVIDER_RESPONSE_ERROR')
    if market == 'kr':
        meta, trades = payload.get('output1'), payload.get('output2')
        if not isinstance(meta, dict) or meta.get('rprs_mrkt_kor_name') != marker:
            raise ValueError('KIS_VENUE_UNVERIFIED')
        clock_key, price_key, qty_key = 'stck_cntg_hour', 'stck_pbpr', 'cnqn'
    else:
        # The US trade list is output1. Check optional response metadata only
        # for the same explicitly supported fields, without inferring a clock
        # or an execution price from other objects.
        meta, trades = payload.get('output2'), payload.get('output1')
        if not isinstance(meta, dict):
            meta = {}
        clock_key, price_key, qty_key = 'khms', 'last', 'evol'
    if not isinstance(trades, list):
        raise ValueError('KIS_TRADE_SHAPE_UNVERIFIED')
    # Both APIs quote times in KST; current premarket is within one KST date.
    # Do NOT infer date across midnight or outside the verified opening.
    date_kst = checked.astimezone(SEOUL).date()
    if received.astimezone(SEOUL).date() != date_kst:
        raise ValueError('KIS_TRADE_DATE_AMBIGUOUS')
    # Envelope and metadata contradictions apply to the entire response,
    # including an empty list. An unqualified response is not 'NO_TRADE'.
    for item in (payload, meta):
        _check_explicit_security(item, security, market)
        _check_explicit_trade_date(item, date_kst, session, market)
    if not trades:
        return None
    parsed = []
    for trade in trades:
        if not isinstance(trade, dict):
            raise ValueError('KIS_TRADE_SHAPE_UNVERIFIED')
        _check_explicit_security(trade, security, market)
        if market == 'kr' and 'rprs_mrkt_kor_name' in trade and trade['rprs_mrkt_kor_name'] != marker:
            raise ValueError('KIS_VENUE_UNVERIFIED')
        if market == 'us' and trade.get('mtyp') != marker:
            continue
        clock = trade.get(clock_key)
        if not isinstance(clock, str) or not re.fullmatch(r'[0-9]{6}', clock):
            raise ValueError('KIS_TRADE_CLOCK_UNVERIFIED')
        observed = datetime.strptime(date_kst.strftime('%Y%m%d') + clock, '%Y%m%d%H%M%S').replace(tzinfo=SEOUL)
        if not _in_session(observed, session, market):
            continue
        if observed > received:
            raise ValueError('KIS_FUTURE_TRADE')
        # If date fields are present, never ignore a contradiction.
        _check_explicit_trade_date(trade, date_kst, session, market)
        value = _positive_number(trade.get(price_key))
        _positive_number(trade.get(qty_key))
        parsed.append((observed, value))
    if not parsed:
        raise ValueError('KIS_OPENING_TRADE_NOT_ESTABLISHED')
    latest_time = max(observed for observed, _ in parsed)
    latest_values = {value for observed, value in parsed if observed == latest_time}
    if len(latest_values) != 1:
        raise ValueError('KIS_LATEST_TRADE_AMBIGUOUS')
    value, = latest_values
    return latest_time, value


async def collect_kis_rest_opening(result, rows, *, market, opening_session, cutoff,
                                   settings, capture, remaining, clock, transport=None, probe=False):
    """Populate existing coverage/requests/typed quotes; no request without custody."""
    mode = getattr(settings, f'kis_opening_rest_{market}_mode', 'off')
    if market not in _PROBES or mode not in {'probe', 'verified'} or (probe and mode != 'probe'):
        return False
    marker = _market_marker(settings, market)
    evidence = SYNTHETIC if transport is not None else _LIVE
    tr_id, path = (_KR_TR, _KR_PATH) if market == 'kr' else (_US_TR, _US_PATH)
    rows = tuple(rows)
    tickers = Counter(row.get('ticker') for row in rows)
    securities = Counter(((row.get('preopen') or {}).get('security') or {}).get('canonical_security_id')
                          for row in rows)
    result.setdefault('quotes', {})
    result.setdefault('requests', {})

    def cover(row, status, reason, **details):
        ticker = row.get('ticker')
        security = _identity(row, market)
        coverage = dict(topic='quotes', provider=_PROVIDER, transport='REST',
            market=market, currency='KRW' if market == 'kr' else 'USD', tr_id=tr_id,
            ticker=ticker, status=status, reason=reason, evidence_class=evidence,
            http_capture=dict(status='NO_REQUEST', attempts=[]))
        if security:
            coverage['security_id'] = security['canonical_security_id']
        coverage.update(details)
        result['coverage'].append(coverage)

    stop_reason = None
    credentials = token = store = None
    if capture is None:
        stop_reason = 'KIS_CAPTURE_REQUIRED'
    elif mode == 'verified' and marker is None:
        stop_reason = 'KIS_MARKET_CONTRACT_UNVERIFIED'
    elif not _in_session(clock(), opening_session, market):
        stop_reason = 'KIS_OUTSIDE_OPENING_SESSION'
    elif remaining() <= 0:
        stop_reason = 'COLLECTION_DEADLINE_REACHED'
    else:
        try:
            credentials, store = _credentials(settings), shared_store(settings)
            # Readers do not refresh, even on an expired token. The authorized
            # existing shared issuer remains the only issuance path.
            if credentials and store:
                token = store.valid(credentials, clock())
            if not token:
                stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
        except (OSError, ValueError, TypeError, AttributeError):
            stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
    if not rows:
        result['coverage'].append(dict(topic='quotes', provider=_PROVIDER, transport='REST',
            market=market, tr_id=tr_id, status='NOT_QUERIED', reason='LOOKUP_ROSTER_EMPTY',
            http_capture=dict(status='NO_REQUEST', attempts=[])))
        return True

    if stop_reason:
        for row in rows:
            cover(row, 'NOT_QUERIED', stop_reason)
        return True
    capture.protect_secrets(*credentials, token)
    headers = {'authorization': 'Bearer ' + token, 'appkey': credentials[0],
               'appsecret': credentials[1], 'tr_id': tr_id, 'custtype': 'P',
               'accept': 'application/json', 'accept-encoding': 'identity'}
    async with httpx.AsyncClient(follow_redirects=False, transport=transport,
                                event_hooks=capture.hooks, trust_env=False) as client:
        spacing_pending = False
        for row in rows:
            security = _identity(row, market)
            if mode == 'probe' and row.get('ticker') != _PROBES[market]:
                cover(row, 'NOT_QUERIED', 'KIS_REPRESENTATIVE_ONLY')
                continue
            if (not security or tickers[security['ticker']] != 1
                    or securities[security['canonical_security_id']] != 1):
                cover(row, 'NOT_QUERIED', 'KIS_SECURITY_IDENTITY_UNVERIFIED')
                continue
            if stop_reason:
                cover(row, 'NOT_QUERIED', stop_reason)
                continue
            # Reuse the existing KIS lane's conservative spacing. No request
            # is delayed beyond the opening budget simply to exhaust the roster.
            if spacing_pending:
                if remaining() <= KIS_MIN_SPACING_SECONDS:
                    cover(row, 'NOT_QUERIED', 'COLLECTION_DEADLINE_REACHED')
                    continue
                await asyncio.sleep(KIS_MIN_SPACING_SECONDS)
            checked = clock()
            if remaining() <= 0:
                cover(row, 'NOT_QUERIED', 'COLLECTION_DEADLINE_REACHED')
                continue
            if not _in_session(checked, opening_session, market):
                cover(row, 'NOT_QUERIED', 'KIS_OUTSIDE_OPENING_SESSION')
                continue
            # Stop if token cannot safely cover the next read. Never refresh or retry.
            try:
                if store.valid(credentials, checked) != token:
                    stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
            except (OSError, ValueError, TypeError):
                stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
            if stop_reason:
                cover(row, 'NOT_QUERIED', stop_reason)
                continue
            params = _params(security, market, checked)
            scope = dict(provider=_PROVIDER, topic='quotes', market=market, transport='REST',
                         tr_id=tr_id, ticker=security['ticker'], security_id=security['canonical_security_id'],
                         evidence_class=evidence, mode=mode, opening_session=opening_session.isoformat())
            # Existing shared opening capture hooks are sequential; do not overlap a scope.
            if capture.active or capture.scope:
                cover(row, 'NOT_QUERIED', 'KIS_CAPTURE_BUSY')
                continue
            capture.start(scope)
            result['requests'][_PROVIDER] = result['requests'].get(_PROVIDER, 0) + 1
            spacing_pending = True
            status, outcome = None, 'FAILED'
            try:
                async with asyncio.timeout(min(_READ_SECONDS, remaining())):
                    async with client.stream('GET', ORIGIN + path, params=params, headers=headers,
                            extensions={'opening_body_limit': _BODY_LIMIT}) as response:
                        status = response.status_code
                outcome = 'RESPONSE_CAPTURED' if status == 200 else f'HTTP_{status}'
            except (TimeoutError, httpx.TimeoutException):
                outcome = 'TIMEOUT'
            except (httpx.RequestError, ValueError, OSError):
                outcome = 'SOURCE_OR_PAYLOAD_UNAVAILABLE'
            finally:
                refs, summary = capture.finish(outcome)
            details = dict(http_capture=summary)
            if summary['attempts']:
                details['queried_at'] = summary['attempts'][0]['requested_at']
            if refs:
                details['http_receipts'] = refs
            # The response hook records HTTP headers before reading the body.
            # A timeout/read error in the hook can prevent stream() from
            # returning a response, leaving the in-scope status unset. Use the
            # captured status to stop subsequent reads even without a body.
            # This grants no quote authority to an incomplete capture.
            if status is None and len(summary['attempts']) == 1:
                rejected_status = summary['attempts'][0].get('http_status')
                if rejected_status in (401, 403, 429):
                    status = rejected_status
            if status == 401:
                if transport is None:
                    try:
                        store.invalidate(credentials, token)
                    except (OSError, ValueError):
                        pass
                stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
            elif status == 429:
                stop_reason = 'RATE_LIMITED'
            elif status == 403:
                stop_reason = 'KIS_PERMISSION_DENIED'
            if outcome == 'TIMEOUT':
                cover(row, 'TIMEOUT', 'TIMEOUT', **details)
                continue
            try:
                body, receipt = _retained_body(capture, summary, refs)
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                cover(row, 'FAILED', outcome if status is None else 'KIS_CAPTURE_UNAVAILABLE', **details)
                continue
            details.update(received_at=receipt['received_at'], raw_sha256=receipt['raw_sha256'])
            if expired_response(status, body):
                if status != 401 and transport is None:
                    try:
                        store.invalidate(credentials, token)
                    except (OSError, ValueError):
                        pass
                stop_reason = 'KIS_SHARED_TOKEN_UNAVAILABLE'
                cover(row, 'FAILED', 'KIS_SHARED_TOKEN_REJECTED', **details)
                continue
            if status != 200:
                cover(row, 'FAILED', f'HTTP_{status}', **details)
                continue
            try:
                body_json = json.loads(body)
                if not isinstance(body_json, dict):
                    raise ValueError('KIS_TRADE_SHAPE_UNVERIFIED')
                # A non-success envelope may be rate or entitlement related.
                # Stop the market's remaining reads rather than repeatedly hit it.
                if body_json.get('rt_cd') != '0':
                    stop_reason = 'KIS_PROVIDER_RESPONSE_ERROR'
                    cover(row, 'FAILED', stop_reason, **details)
                    continue
                received = datetime.fromisoformat(receipt['received_at'])
                requested = datetime.fromisoformat(receipt['requested_at'])
                if (requested.utcoffset() is None or received.utcoffset() is None
                        or not checked <= requested <= received <= cutoff
                        or not _in_session(requested, opening_session, market)
                        or not _in_session(received, opening_session, market)):
                    raise ValueError('KIS_CAPTURE_OUTSIDE_OPENING')
                if mode == 'probe':
                    cover(row, 'UNAVAILABLE', 'KIS_PROBE_RETAINED_UNVERIFIED', **details)
                    continue
                selected = _select_trade(body_json, market=market, marker=marker, session=opening_session,
                                        security=security, checked=requested, received=received)
                if selected is None:
                    cover(row, 'NO_TRADE', 'NO_TRADE', **details)
                    continue
                observed, value = selected
                details['observed_at'] = observed.isoformat()
                if (received - observed).total_seconds() > _MAX_AGE_SECONDS:
                    cover(row, 'STALE', 'STALE', **details)
                    continue
                comparable = _share_basis_comparable(security)
                quote = KisOpeningQuote(security['ticker'], security['canonical_security_id'], value,
                    observed, received, refs[0]['receipt_sha256'], receipt['raw_sha256'], evidence,
                    market=market, currency='KRW' if market == 'kr' else 'USD', transport='REST', tr_id=tr_id,
                    observation_only=(not comparable or evidence == SYNTHETIC),
                    share_basis_comparable=comparable, adjustment_basis='unadjusted',
                    max_age_seconds=_MAX_AGE_SECONDS)
                result['quotes'][security['ticker']] = quote
                cover(row, 'OBSERVED', 'ACTUAL_TRADE', **details)
            except (ValueError, TypeError, KeyError, RecursionError, ArithmeticError):
                cover(row, 'UNAVAILABLE', 'KIS_TRADE_CONTRACT_UNVERIFIED', **details)
    return True
