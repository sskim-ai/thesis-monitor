"""Small, Source-bound lookup rows for a completed regular cohort."""
import re
from datetime import datetime

from app.services.monitoring_summary import preopen_source_context
from app.services.unified_snapshot_contract import digest


def _lookup(ticker, projection):
    security = projection.get('security') if isinstance(projection, dict) else None
    if (not isinstance(security, dict) or security.get('ticker') != ticker or not security.get('canonical_security_id')
            or not security.get('canonical_company_id') or not security.get('company_name')):
        return {'ticker': ticker}
    watermarks = {}
    receipts = projection.get('event_watermarks')
    for provider, receipt in (receipts.items() if isinstance(receipts, dict) else ()):
        if not isinstance(receipt, dict) or receipt.get('status') != 'CHECKED':
            continue
        try:
            start, end, cutoff = (datetime.fromisoformat(receipt[k]) for k in (
                'requested_at', 'received_at', 'source_query_cutoff'))
            if (all(d.utcoffset() is not None for d in (start, end, cutoff))
                    and start <= end and cutoff <= end
                    and re.fullmatch('[0-9a-f]{64}', receipt.get('source_receipt_sha256') or '')):
                watermarks[provider] = receipt
        except (KeyError, TypeError, ValueError):
            continue
    return dict(ticker=ticker, preopen=dict(security=security, event_watermarks=watermarks))


def roster_projection(snapshot, snapshot_pin):
    binding = snapshot['child_binding']
    collection = snapshot['collection']
    source = collection['monitoring_input']
    envelope = collection['production_envelope']
    subjects = tuple(envelope['subjects'])
    if (collection['market'] != binding['market'] or envelope['generation_id'] != binding['run_id']
            or source['source_generation_id'] != binding['source_generation']
            or list(subjects) != binding['message_ids'][2:] or len(set(subjects)) != len(subjects)):
        raise ValueError('preopen_roster_source_binding')
    rows = []
    for ticker in subjects:
        stock = source.get('stocks', {}).get(ticker) or {}
        row = {'ticker': ticker}
        if isinstance(stock, dict) and (stock.get('ticker'), stock.get('market'), stock.get('fresh_run_id')) == (
                ticker, binding['market'], binding['source_generation']):
            try:
                candidate = _lookup(ticker, preopen_source_context(stock))
                sid = candidate['preopen']['security']['canonical_security_id']
                if sid == stock['valuation_view']['security_id']:
                    row = candidate
            except (KeyError, TypeError, ValueError, AttributeError):
                pass  # Optional identity or event evidence is malformed for this stock only.
        rows.append(row)
    payload = dict(version=1, snapshot_sha256=snapshot_pin,
                   consumed_source_sha256=binding['consumed_source_sha256'], generation=binding['run_id'],
                   source_generation=binding['source_generation'], market=binding['market'], rows=rows)
    return dict(**payload, sha256=digest(payload))


def verified_roster(record, base):
    value = {k:v for k,v in record.items() if k != 'sha256'}
    binding = base.terminal['child_binding']
    if (record['sha256'] != digest(value) or value['version'] != 1
            or value['generation'] != binding['run_id'] or value['source_generation'] != binding['source_generation']
            or value['snapshot_sha256'] != base.snapshot_pin or value['market'] != binding['market']
            or value['consumed_source_sha256'] != binding['consumed_source_sha256']
            or [r['ticker'] for r in value['rows']] != list(base.subjects)):
        raise ValueError('preopen_roster_terminal_drift')
    return {r['ticker']:r for r in value['rows']}


def query_rows(base):
    # Source acceptance may precede an eventual model failure. A separately
    # verified current Source roster can still authorize bounded lookups; it
    # never supplies an accepted investment decision or a current quote.
    recovered = getattr(base, 'lookup_rows', ())
    if recovered:
        return tuple(recovered)
    if not base.is_current:
        return ()
    by_id = {r['ticker']:r for r in base.rows}
    regular = {t:_lookup(t, by_id.get(t, {}).get('preopen') or {}) for t in base.subjects}
    missing = [t for t in base.subjects if 'preopen' not in regular[t]]
    if not missing or not base.terminal.get('child_binding', {}).get('include_summary'):
        return tuple(regular[t] for t in base.subjects)
    try:
        record = base.terminal.get('preopen_roster')
        if record is None:
            record = roster_projection(base.source_snapshot(), base.snapshot_pin)
        saved = verified_roster(record, base)
        for ticker in missing:
            regular[ticker] = _lookup(ticker, saved[ticker].get('preopen') or {})
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        # Unavailable optional Source data only limits the affected lookup targets.
        pass
    return tuple(regular[t] for t in base.subjects)


def current_membership_rows(base, current_subjects, *, unbased=()):
    """Filter the verified lookup roster, and mark newly enrolled subjects for display only.
    The original base (including its proof and message hashes) stays untouched.
    """
    lookups = base.query_rows()
    if current_subjects is None:
        if (getattr(base, 'lookup_source', None) or {}).get('kind') == 'CURRENT_REGISTRATION_IDENTITY_ONLY':
            return (), ()
        return lookups, lookups
    active = tuple(current_subjects)
    if len(active) != len(set(active)):
        raise ValueError("preopen_duplicate_current_membership")
    existing = {r["ticker"]: r for r in lookups if r["ticker"] not in unbased}
    return (tuple(existing[t] for t in active if t in existing),
            tuple({"ticker":t,"awaiting_new_base":True} if t in unbased else existing.get(t, {"ticker": t}) for t in active))
