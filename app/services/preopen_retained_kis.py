"""Bind one retained KIS stock trade and one fixed-contract trade to opening output."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from app.services.market_session import NEW_YORK, SEOUL
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes, sha256_bytes
from app.services.unified_snapshot_contract import digest


CONTRACT = 'kis-opening-market-ws-v1'
SYNTHETIC = 'SYNTHETIC_CONTRACT_FIXTURE'
_SHA = re.compile(r'[0-9a-f]{64}')
_SYMBOL = re.compile(r'[A-Z0-9.\-]{1,24}')
_STOCK = 'HDFSCNT0'
_FUTURE = 'HDFFF020'
_STOCK_EXCHANGE = {'NASDAQ': 'NAS', 'NYSE': 'NYS', 'AMEX': 'AMS'}
_CHICAGO = ZoneInfo('America/Chicago')
_MAX_FRESH_SECONDS = 60
_RECEIPT_FIELDS = {'contract', 'provider', 'transport', 'body_status', 'tr_id', 'tr_key', 'requested_at',
                   'ack_received_at', 'received_at', 'ack_sha256', 'raw_sha256', 'raw_bytes', 'mapping_sha256',
                   'evidence_class'}
_MAPPING_FIELDS = {'tr_id', 'tr_key', 'original_master_sha256', 'protocol_proof_sha256', 'exchange', 'currency'}
_STOCK_FIELDS = {'ticker', 'security_id', 'share_class', 'pre_market_code'}
_FUTURE_FIELDS = {'contract_code', 'expiration', 'roll_date', 'active_trade_code', 'trade_clock', 'session_clock',
                  'price_scale', 'price_encoding', 'price_unit'}


@dataclass(frozen=True)
class RetainedKisOpening:
    directory: Path
    receipt_sha256: tuple[str, ...]


@dataclass(frozen=True)
class KisOpeningQuote:
    ticker: str
    security_id: str
    value: Decimal
    observed_at: datetime
    received_at: datetime
    receipt_sha256: str
    raw_sha256: str
    evidence_class: str

    # Defaults preserve retained US WebSocket fixtures. The live REST adapter
    # supplies its own market, currency, route and positively proven price basis.
    market: str = 'us'
    currency: str = 'USD'
    transport: str = 'WEBSOCKET'
    tr_id: str = _STOCK
    observation_only: bool = True
    share_basis_comparable: bool = True
    max_age_seconds: int = _MAX_FRESH_SECONDS
    adjustment_basis: str = 'unadjusted'

    def matches_coverage(self, row):
        return (row.get('ticker') == self.ticker and row.get('tr_id') == self.tr_id
                and row.get('transport') == self.transport
                and (self.transport == 'WEBSOCKET' or
                     (row.get('market') == self.market and row.get('currency') == self.currency))
                and row.get('evidence_class') == self.evidence_class
                and row.get('observed_at') == self.observed_at.isoformat()
                and row.get('received_at') == self.received_at.isoformat())

    def comparison_input(self):
        return dict(security_id=self.security_id, market=self.market, currency=self.currency,
            source='kis 합성' if self.evidence_class == SYNTHETIC else 'kis', evidence_class=self.evidence_class,
            value=self.value, market_session='pre_market', share_basis_comparable=self.share_basis_comparable,
            adjustment_basis=self.adjustment_basis, observation_only=(self.observation_only or self.evidence_class != 'PROVIDER_LIVE'),
            max_age_seconds=min(self.max_age_seconds, _MAX_FRESH_SECONDS),
            latency_seconds=(self.received_at - self.observed_at).total_seconds(),
            observation_timestamp=self.observed_at.isoformat(), retrieved_at=self.received_at.isoformat())


def _clock(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError('UNZONED_CAPTURE_CLOCK')
    return parsed


def _trade_clock(day, clock, zone):
    if not re.fullmatch(r'[0-9]{8}', day) or not re.fullmatch(r'[0-9]{6}', clock):
        raise ValueError('INVALID_TRADE_CLOCK')
    return datetime.strptime(day + clock, '%Y%m%d%H%M%S').replace(tzinfo=zone)


def _decimal(value):
    if not re.fullmatch(r'[0-9]{1,16}(?:\.[0-9]{1,8})?', value):
        raise ValueError('INVALID_TRADE_NUMBER')
    amount = Decimal(value)
    if not amount > 0:
        raise ValueError('NONPOSITIVE_TRADE_NUMBER')
    return amount


def _bounded_read(directory, name, limit):
    path = plain_path(directory / name)
    if not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError('CAPTURE_FILE_UNAVAILABLE')
    content = path.read_bytes()
    if not 0 < len(content) <= limit:
        raise ValueError('CAPTURE_FILE_UNAVAILABLE')
    return content


def _pinned_read(directory, prefix, pin, extension, limit):
    if not _SHA.fullmatch(pin):
        raise ValueError('INVALID_CAPTURE_PIN')
    name = f'{prefix}-{pin}.{extension}'
    content = _bounded_read(directory, name, limit)
    if sha256_bytes(content) != pin:
        raise ValueError('CAPTURE_BYTES_MISMATCH')
    return name, content


def _capture(directory, pin, start, cutoff):
    if not _SHA.fullmatch(pin):
        raise ValueError('INVALID_RECEIPT_PIN')
    name = f'receipt-{pin}.json'
    raw_receipt = _bounded_read(directory, name, 16_000)
    receipt = json.loads(raw_receipt)
    if (set(receipt) != _RECEIPT_FIELDS or digest(receipt) != pin
            or receipt['contract'] != CONTRACT or receipt['provider'] != 'kis'
            or receipt['transport'] != 'WEBSOCKET' or receipt['body_status'] != 'RETAINED'
            or receipt['evidence_class'] not in {'PROVIDER_RETAINED', SYNTHETIC}
            or receipt['tr_id'] not in {_STOCK, _FUTURE}):
        raise ValueError('CAPTURE_RECEIPT_MISMATCH')
    requested, confirmed, received = (_clock(receipt[key])
        for key in ('requested_at', 'ack_received_at', 'received_at'))
    if not start <= requested <= confirmed <= received <= cutoff:
        raise ValueError('CAPTURE_OUTSIDE_OPENING')
    ack_name, raw_ack = _pinned_read(directory, 'ws-ack', receipt['ack_sha256'], 'json', 8_000)
    ack = json.loads(raw_ack)
    # The persisted acknowledgement is its public projection. Never require or copy a WS key or IV.
    if (set(ack) != {'header', 'body'} or set(ack['header']) != {'tr_id', 'tr_key'}
            or set(ack['body']) != {'rt_cd', 'msg1'}
            or ack['header'] != {key: receipt[key] for key in ('tr_id', 'tr_key')}
            or ack['body']['rt_cd'] != '0' or ack['body']['msg1'] != 'SUBSCRIBE SUCCESS'):
        raise ValueError('SUBSCRIPTION_NOT_CONFIRMED')
    frame_name, raw = _pinned_read(directory, 'body', receipt['raw_sha256'], 'bin', 16_000)
    if receipt['raw_bytes'] != len(raw):
        raise ValueError('CAPTURE_LENGTH_MISMATCH')
    mapping_name, raw_mapping = _pinned_read(directory, 'ws-mapping', receipt['mapping_sha256'], 'json', 8_000)
    mapping = json.loads(raw_mapping)
    specific_fields = _STOCK_FIELDS if receipt['tr_id'] == _STOCK else _FUTURE_FIELDS
    if (set(mapping) != _MAPPING_FIELDS | specific_fields or mapping['tr_id'] != receipt['tr_id']
            or mapping['tr_key'] != receipt['tr_key']):
        raise ValueError('MAPPING_SCOPE_MISMATCH')
    master_proof = _pinned_read(directory, 'ws-master', mapping['original_master_sha256'], 'bin', 4_000_000)
    protocol_proof = _pinned_read(directory, 'ws-protocol', mapping['protocol_proof_sha256'], 'bin', 256_000)
    if receipt['tr_id'] == _FUTURE:
        _future_master(mapping, master_proof[1])
    plain, tr_id, count, data = raw.decode('ascii').split('|', 3)
    fields = data.split('^')
    size = 26 if tr_id == _STOCK else 25
    if plain != '0' or tr_id != receipt['tr_id'] or count not in {'1', '001'} or len(fields) != size:
        raise ValueError('UNKNOWN_TRADE_FRAME')
    copies = ((name, raw_receipt), (ack_name, raw_ack), (frame_name, raw), (mapping_name, raw_mapping),
              master_proof, protocol_proof)
    return receipt, mapping, fields, received, copies


def _future_master(mapping, raw):
    # The KIS example slices the CP949-decoded row relative to the tail, including
    # a newline. These equivalent offsets exclude the line ending.
    rows = [row for row in raw.decode('cp949').splitlines() if row[:32].strip() == mapping['tr_key']]
    if len(rows) != 1 or len(rows[0]) < 123:
        raise ValueError('FUTURES_MASTER_MISMATCH')
    exchange, scale = rows[0][-91:-81].strip(), rows[0][-63:-58].strip()
    if exchange != 'CME' or not re.fullmatch(r'[0-9]{1,5}', scale) or int(scale) != mapping['price_scale']:
        raise ValueError('FUTURES_MASTER_MISMATCH')


def _stock(fields, mapping, rows, session):
    ticker, exchange = mapping['ticker'], mapping['exchange']
    selected = [row['preopen']['security'] for row in rows if row['ticker'] == ticker and row.get('preopen')]
    if (len(selected) != 1 or not _SYMBOL.fullmatch(ticker) or exchange not in _STOCK_EXCHANGE
            or mapping['currency'] != 'USD'
            or tuple(selected[0].get(k) for k in ('canonical_security_id', 'exchange', 'share_class', 'country'))
            != (mapping['security_id'], exchange, mapping['share_class'], 'US')
            or mapping['tr_key'] != 'D' + _STOCK_EXCHANGE[exchange] + ticker
            or fields[:2] != [mapping['tr_key'], ticker]
            or not mapping['pre_market_code'] or fields[25] != mapping['pre_market_code']
            or not re.fullmatch(r'[0-8]', fields[2])):
        raise ValueError('STOCK_IDENTITY_OR_SESSION_MISMATCH')
    observed = _trade_clock(fields[4], fields[5], NEW_YORK)
    if (fields[3] != session.strftime('%Y%m%d')
            or observed != _trade_clock(fields[6], fields[7], SEOUL)):
        raise ValueError('STOCK_TRADE_CLOCK_MISMATCH')
    value = _decimal(fields[11])
    _decimal(fields[19])
    if value.as_tuple().exponent < -int(fields[2]):
        raise ValueError('STOCK_PRICE_SCALE_MISMATCH')
    return value, observed


def _future(fields, mapping, session):
    scale = mapping['price_scale']
    expiry, roll = (date.fromisoformat(mapping[key]) for key in ('expiration', 'roll_date'))
    if (mapping['exchange'] != 'CME' or mapping['currency'] != 'USD' or mapping['price_unit'] != 'INDEX_POINTS'
            or not _SYMBOL.fullmatch(mapping['contract_code'])
            or fields[0] != mapping['tr_key'] or fields[1] != session.strftime('%Y%m%d')
            or not session < roll <= expiry or not mapping['active_trade_code']
            or fields[9] != mapping['active_trade_code']
            or mapping['trade_clock'] != 'TRADE_RECV_DATE_TIME_KST'
            or mapping['session_clock'] not in {'CME_LOCAL', 'KST'}
            or type(scale) is not int or not 0 <= scale <= 8):
        raise ValueError('FUTURES_CONTRACT_OR_SCALE_MISMATCH')
    zone = SEOUL if mapping['session_clock'] == 'KST' else _CHICAGO
    opened, closed = (_trade_clock(fields[pos], fields[pos + 1], zone) for pos in (2, 4))
    # The reviewed protocol mapping must establish that RECV_DATE/TIME describes
    # a trade in KST. The field names alone do not establish its clock semantics.
    observed = _trade_clock(fields[7], fields[8], SEOUL)
    if not opened <= observed < closed or closed - opened > timedelta(hours=25):
        raise ValueError('FUTURES_TRADE_OUTSIDE_CONTRACT_SESSION')
    _decimal(fields[11])
    value = _decimal(fields[10])
    encoding = mapping['price_encoding']
    if encoding == 'SCALED_INTEGER' and '.' not in fields[10]:
        value = value.scaleb(-scale)
    elif encoding != 'DECIMAL' or value.as_tuple().exponent < -scale:
        raise ValueError('FUTURES_PRICE_ENCODING_MISMATCH')
    return value, observed


def _retain(directory, copies):
    for name, raw in copies:
        target = plain_path(directory / name)
        try:
            durable_bytes(target, raw, exclusive=True)
        except FileExistsError:
            if target.read_bytes() != raw:
                raise ValueError('RETAINED_BYTES_COLLISION') from None


def attach_retained_kis_opening(sources, rows, retained, capture_directory, *, session, start, cutoff):
    """Append only observations derived here, independently of the HTTP collectors."""
    seen = set()
    for pin in retained.receipt_sha256:
        coverage = dict(topic='market_trade', provider='kis', transport='WEBSOCKET',
                        status='UNAVAILABLE', reason='RETAINED_TRADE_UNAVAILABLE')
        sources['coverage'].append(coverage)
        try:
            receipt, mapping, fields, received, copies = _capture(retained.directory, pin, start, cutoff)
            tr_id = receipt['tr_id']
            stock = tr_id == _STOCK
            # Stock feeds reuse one TR ID across the entire roster. Deduplicate
            # by subscription key, not by TR ID; invalid receipts cannot reserve a key.
            scope = (tr_id, receipt['tr_key'] if stock else None)
            if scope in seen:
                raise ValueError('DUPLICATE_TRADE_SCOPE')
            value, observed = _stock(fields, mapping, rows, session) if stock else _future(fields, mapping, session)
            if not start <= observed <= received <= cutoff <= observed + timedelta(seconds=_MAX_FRESH_SECONDS):
                raise ValueError('TRADE_OUTSIDE_OPENING_OR_STALE')
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            if isinstance(exc, ValueError) and str(exc).isupper() and str(exc).replace('_', '').isalpha():
                coverage['reason'] = str(exc)
            continue
        try:
            _retain(capture_directory, copies)
        except (OSError, ValueError):
            coverage['reason'] = 'RETAINED_TRADE_WRITE_FAILED'
            continue
        seen.add(scope)
        reference = dict(receipt_sha256=pin, receipt_path=f'source/receipt-{pin}.json')
        sources.setdefault('source_receipts', []).append(reference)
        coverage.update(topic='quotes' if stock else 'market', status='OBSERVED', reason='RETAINED_TRADE',
                        ws_receipt=reference, raw_sha256=receipt['raw_sha256'], tr_id=tr_id,
                        evidence_class=receipt['evidence_class'], observed_at=observed.isoformat(),
                        received_at=received.isoformat())
        if stock:
            ticker = mapping['ticker']
            coverage.update(ticker=ticker, security_id=mapping['security_id'])
            quotes = sources.setdefault('quotes', {})
            # Retained evidence must never replace a newly captured live quote.
            prior = quotes.get(ticker)
            if not isinstance(prior, KisOpeningQuote) or prior.evidence_class != 'PROVIDER_LIVE':
                quotes[ticker] = KisOpeningQuote(
                    ticker, mapping['security_id'], value, observed, received, pin, receipt['raw_sha256'],
                    receipt['evidence_class'])
        else:
            contract = mapping['contract_code']
            coverage['contract_code'] = contract
            if receipt['evidence_class'] != SYNTHETIC:
                sources['coverage'][:] = [row for row in sources['coverage'] if not (
                    row.get('topic') == 'market' and row.get('provider') == 'futures'
                    and row['status'] == 'UNAVAILABLE')]
            sources['market'].append(dict(series=contract, contract_code=contract, provider='kis',
                value=str(value), unit='pt', currency='USD', exchange='CME', observed_date=str(session),
                observation_scope='CURRENT_FIXED_CONTRACT_TRADE', observation_timestamp=observed.isoformat(),
                retrieved_at=received.isoformat(), latency_seconds=(received - observed).total_seconds(),
                evidence_class=receipt['evidence_class'],
                observation_origin='RETAINED_WS', source_fact_status='OBSERVATION_ONLY',
                receipt=reference, raw_sha256=receipt['raw_sha256']))
