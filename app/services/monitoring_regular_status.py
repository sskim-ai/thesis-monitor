"""Join the scheduled view to today's membership, without granting decision authority."""
from datetime import date, datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from app.services.monitoring_regular_evidence import CONTRACT, evidence, root_path
from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import load_json
from app.services.unified_snapshot_contract import digest

KST = ZoneInfo('Asia/Seoul')
ERRORS = (ValueError, TypeError, KeyError, AttributeError, LookupError, OSError, OverflowError)
DECISIONS = ('overall', 'economic_attractiveness', 'new_buyer', 'holder')


def _expected(market, now):
    # Same clock and exchange calendar as enrollment and scheduled selection.
    from app.services.unified_market_run import scheduled_slots, target_session
    day = now.astimezone(KST).date()
    for _ in range(14):
        slot = scheduled_slots(market, day)[0]
        if slot <= now:
            session = target_session(market, slot)
            if session is not None:
                return session, slot
        day -= timedelta(days=1)
    raise ValueError('regular_session_unknown')


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('missing_regular_time_zone')
    return stamp


def _read(root, market, day, now, *, needed=None):
    path = plain_path(root / f'monitoring-{market}-{day}.json')
    if not path.exists():
        return None
    envelope = load_json(path)
    payload = envelope['payload']
    if needed is not None:
        # An old projection cannot contribute a price or decision. Skip heavy
        # terminal reads unless there is an accepted row still worth verifying.
        choices = (payload['selected'], payload['attempt'].get('original'))
        if not any(base and any(base['rows'].get(t, {}).get('status') == 'COMPLETE'
                               for t in needed) for base in choices):
            return None
    if (digest(payload) != envelope['sha256']
            or (payload['contract'], payload['market'], payload['session']) != (CONTRACT, market, str(day))
            or payload['evidence'] != evidence(root, market, day)):
        raise ValueError('regular_view_unverified')
    attempt = payload['attempt']
    if attempt['status'] not in ('MISSING', 'FAILED', 'PARTIAL', 'COMPLETE'):
        raise ValueError('regular_attempt_unverified')
    for selected in (payload['selected'], attempt.get('original')):
        if selected is None:
            continue
        expected = f'local-{market}-{day}'
        if selected['kind'] == 'REGULAR_BACKFILL':
            if attempt['status'] not in ('MISSING', 'FAILED', 'PARTIAL') or selected['status'] != 'COMPLETE':
                raise ValueError('invalid_backfill')
            expected += rf'-once-{market}-[0-9]{{8}}-[a-z0-9]{{8}}'
        elif selected['kind'] != 'REGULAR' or selected['status'] != attempt['status']:
            raise ValueError('invalid_regular_kind')
        cutoff = _stamp(selected['cutoff'])
        captured = selected.get('roster_captured_at')
        if (captured and _stamp(captured) > cutoff
                or not re.fullmatch(expected + '-consumer', selected['generation'])
                or not re.fullmatch('[0-9a-f]{64}', selected['messages_sha256'])
                or cutoff > now or selected['completed_at'] and not cutoff <= _stamp(selected['completed_at']) <= now
                or not isinstance(selected['rows'], dict)):
            raise ValueError('regular_generation_unverified')
    return payload


def _pending(root, market, day):
    """An intent without a terminal proves no completion or worker liveness."""
    directory = root / f'{market}-{day}'
    if plain_path(directory / 'terminal.json').exists():
        return 'UNVERIFIED'
    intent = plain_path(directory / 'intent.json')
    stop = plain_path(directory / 'STOP').exists()
    if not intent.exists():
        return 'UNVERIFIED' if stop else 'MISSING'
    data = load_json(intent)
    if (data.get('market'), data.get('session'), data.get('basis')) != (
            market, str(day), 'LOCAL_OPERATOR_SCHEDULED_NO_SEND') or 'one_shot_tag' in data:
        return 'UNVERIFIED'
    return 'FAILED' if stop else 'IN_PROGRESS'


def _reference(day, selected):
    return dict(session=str(day), roster_captured_at=selected.get('roster_captured_at'), **{k: selected[k] for k in (
        'kind', 'status', 'generation', 'cutoff', 'completed_at', 'messages_sha256')})


def _match(item, identity, selected):
    if not selected:
        return None, 'UNCONFIRMED'
    row = selected['rows'].get(item['ticker'])
    if row is None:
        return None, 'NOT_INCLUDED'
    if (not identity or not identity.canonical_security_id
            or (identity.canonical_security_id, identity.country, identity.exchange) != (
                row.get('security_id'), item['market'], row.get('exchange'))
            or row.get('country') != item['market'] or item['exchange'] != identity.exchange):
        return None, 'IDENTITY_UNVERIFIED'
    return row, row['status']


def _applicability(item, watch, thesis, slot, selected, status):
    if item['category'] != 'ACTIVE':
        return 'HISTORY_ONLY'
    if watch.first_eligible_session and watch.first_eligible_session > slot.date():
        return 'AWAITING_NEW_BASE'
    if not watch.activated_at or not thesis or not thesis.created_at:
        return 'BASIS_UNVERIFIED'
    stamps = (watch.activated_at, thesis.created_at)
    changed = max(t.replace(tzinfo=t.tzinfo or timezone.utc) for t in stamps)
    basis = _stamp(selected.get('roster_captured_at') or selected['cutoff']) if selected else slot
    if changed > basis:
        return 'AWAITING_NEW_BASE'
    if status == 'COMPLETE':
        return 'CURRENT'
    return 'LIMITED' if status == 'UNKNOWN_LIMIT' else 'NO_CURRENT_DECISION'


def _item(item, current, original, slot, watch, identity, thesis):
    row, status = _match(item, identity, current)
    scheduled = original or (current if current and current['kind'] == 'REGULAR' else None)
    _, scheduled_status = _match(item, identity, scheduled)
    applicability = _applicability(item, watch, thesis, slot, current, status)
    data = dict(scheduled_status=scheduled_status, selected_status=status,
                applicability=applicability, last_accepted=None, decision=None)
    if applicability == 'CURRENT':
        data['decision'] = {key: row['decision'].get(key) for key in DECISIONS}
    if status == 'UNKNOWN_LIMIT':
        data['limitation'] = {k: row['limitation'][k] for k in (
            'reason', 'selected_period', 'filing_date', 'age_days', 'cadence_days') if k in row['limitation']}
    return data


def _history(root, market, day, now, needed):
    # Only dated, regular-owner projections are candidates. Validate each against
    # original bytes. Never use directory order, mtime, previous research or QC.
    candidates = []
    for path in root.glob(f'monitoring-{market}-????-??-??.json'):
        try:
            prior = date.fromisoformat(path.stem[-10:])
        except ValueError:
            continue
        if prior < day:
            candidates.append(prior)
    for prior in sorted(candidates, reverse=True):
        try:
            past = _read(root, market, prior, now, needed=needed)
            if past:
                yield prior, past['selected']
                yield prior, past['attempt'].get('original')
        except ERRORS:
            continue


def _market(root, market, now, items, watches, identities, theses):
    day, slot = _expected(market, now)
    info = dict(expected_session=str(day), scheduled_at=slot.isoformat(), selected=None)
    try:
        payload = _read(root, market, day, now)
        attempt = payload['attempt'] if payload else {'status': _pending(root, market, day)}
    except ERRORS:
        payload, attempt = None, {'status': 'UNVERIFIED'}
    selected = payload and payload['selected']
    original = attempt.get('original')
    info['attempt'] = {k: attempt[k] for k in ('status', 'cycle', 'failure', 'roster_captured_at') if k in attempt}
    if original:
        info['attempt']['original'] = _reference(day, original)
    if selected:
        info['selected'] = _reference(day, selected)
    remaining = {}
    for item in items:
        ticker = item['ticker']
        data = _item(item, selected, original, slot, watches[ticker], identities.get(ticker), theses.get(ticker))
        item['regular'] = data
        if identities.get(ticker) is not None:
            remaining[ticker] = item
    def remember(session, source):
        if not source:
            return
        for ticker, item in list(remaining.items()):
            row, status = _match(item, identities[ticker], source)
            if status == 'COMPLETE':
                item['regular']['last_accepted'] = _reference(session, source)
                del remaining[ticker]
    remember(day, selected)
    remember(day, original)
    if remaining:
        for prior, source in _history(root, market, day, now, remaining):
            remember(prior, source)
            if not remaining:
                break
    # A later failed/missing run does not make an old pre-change result usable.
    for item in items:
        data = item['regular']
        prior = data.get('last_accepted')
        if prior and data['applicability'] == 'NO_CURRENT_DECISION':
            ticker = item['ticker']
            if _applicability(item, watches[ticker], theses.get(ticker), slot, prior, None) == 'AWAITING_NEW_BASE':
                data['applicability'] = 'AWAITING_NEW_BASE'
    return info


def attach_regular(items, roots, watches, identities, theses, now):
    result = {}
    for market in ('KR', 'US'):
        group = [item for item in items if item['market'] == market and item['ticker'] in watches]
        if not group:
            continue
        root = (roots or {}).get(market)
        if root is not None:
            try:
                result[market] = _market(root_path(root), market.lower(), now, group, watches, identities, theses)
                continue
            except Exception:
                # A calendar, reader or archive issue must not hide membership.
                pass
        state = 'UNAVAILABLE' if root is not None else 'NOT_CONFIGURED'
        result[market] = dict(attempt=dict(status=state), selected=None)
        for item in group:
            item['regular'] = dict(applicability=state, selected_status='UNCONFIRMED',
                                   scheduled_status='UNCONFIRMED', last_accepted=None, decision=None)
    return result
