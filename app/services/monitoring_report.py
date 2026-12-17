"""Read persisted investor reports; never select new investments or send.

The existing regular projection owns selection, including approved backfills.
Opening pointers own the frozen briefing. Read only their published presentation,
not Source, model prompts, account data or the monitoring database.
"""
from datetime import date as Date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from app.services.market_session import NEW_YORK, SEOUL, is_exchange_session_date
from app.services.monitoring_regular_evidence import root_path
from app.services.monitoring_regular_status import _expected, _pending, _read, _stamp, ERRORS
from app.services.research_artifact_budget import plain_path
from app.services.research_no_send_run import TERMINAL
from app.services.unified_snapshot_contract import digest

# Private writer artifacts can include long analysis texts. Bound file reads;
# return the saved brief or one exact stock message, never whole internal data.
MAX_FILE = 32 * 1024 * 1024
MAX_TEXT_BYTES = 128 * 1024
CALENDAR = {'kr': 'XKRX', 'us': 'XNYS'}
HEX = re.compile(r'[0-9a-f]{64}')


def _bytes(path):
    with plain_path(path).open('rb') as stream:
        body = stream.read(MAX_FILE + 1)
    if len(body) > MAX_FILE:
        raise ValueError('report_artifact_too_large')
    return body


def _json(path):
    return json.loads(_bytes(path))


def _require(condition):
    if not condition:
        raise ValueError('stored_report_binding_changed')


def _opening_expected(market, now):
    from app.services.monitoring_schedule import opening_times
    zone = SEOUL if market == 'kr' else NEW_YORK
    day = now.astimezone(zone).date()
    for _ in range(14):
        slot = datetime.combine(day, opening_times(market, day)[0], zone)
        if slot <= now and is_exchange_session_date(CALENDAR[market], day):
            return day
        day -= timedelta(days=1)
    raise ValueError('opening_session_unknown')


def _regular(root, market, day, now):
    projection = _read(root, market, day, now)
    if projection is None:
        return dict(status=_pending(root, market, day)), None
    attempt, selected = projection['attempt'], projection['selected']
    context = dict(scheduled_attempt=attempt['status'],
                   scheduled_failure=attempt.get('failure'))
    if selected is None:
        return dict(context, status=attempt['status']), None

    generation = selected['generation']
    if selected['kind'] == 'REGULAR_BACKFILL':
        tag = generation.split('-once-', 1)[1].removesuffix('-consumer')
        # _read already verified the generation regex; use its date tag only.
        tag_day = Date.fromisoformat(f'{tag[3:7]}-{tag[7:9]}-{tag[9:11]}')
        cycle = root / 'one-shot' / str(tag_day) / tag
    else:
        cycle = root / f'{market}-{day}'
    outer = _json(cycle / 'terminal.json')
    child_root = cycle / 'results' / 'unified-snapshot-runs' / generation
    child = _json(child_root / 'terminal.json')
    _require(all(outer.get(k) == child.get(k) for k in (
        'status', 'child_binding', 'completed_at', 'messages_sha256', 'messages',
        'investor_report', 'stage_receipts', 'normal_messages_sent', 'failure_notifications_sent')))
    _require(outer['status'] == (TERMINAL if selected['status'] == 'COMPLETE' else "RENDER_VERIFIED_PARTIAL_NO_SEND")
             and outer['normal_messages_sent'] is False
             and outer['failure_notifications_sent'] is False
             and outer['child_binding']['market'] == market
             and outer['child_binding']['run_id'] == generation
             and _stamp(outer['child_binding']['cutoff']) == _stamp(selected['cutoff'])
             and _stamp(outer['completed_at']) == _stamp(selected['completed_at'])
             and outer['messages_sha256'] == selected['messages_sha256'] == digest(outer['messages']))
    context.update(selected_kind=selected['kind'], selected_status=selected['status'],
                   completed_at=selected['completed_at'], roster_captured_at=selected.get('roster_captured_at'),
                   base_session=str(day), generation=generation)
    if not outer.get('investor_report'):
        return dict(context, status='REPORT_UNAVAILABLE'), None
    return context, (child_root / 'render' / 'investor-report', outer['investor_report'], outer['messages'])


def _preopen(root, market, day, now):
    opening = root / 'openings' / market / str(day)
    pointer_path = plain_path(opening / 'completed.json')
    if not pointer_path.is_file():
        # A prepared opening is NOT a completed report and proves no liveness.
        status = 'UNCONFIRMED' if plain_path(opening / 'freeze-intent.json').exists() else 'MISSING'
        return dict(status=status), None
    pointer = _json(pointer_path)
    scope = pointer['scope']
    _require(set(scope) == {'market', 'opening_session', 'destination_fingerprint'}
             and (scope['market'], scope['opening_session']) == (market, str(day))
             and HEX.fullmatch(scope['destination_fingerprint']))
    key = digest(scope)
    relative = f'no-send/{key}/preview.json'
    _require(pointer['preview'] == relative)
    manifest = _json(root / relative)
    _require(pointer['manifest_sha256'] == digest(manifest)
             and manifest['scope'] == scope and manifest['mode'] == 'NO_SEND'
             and manifest['session_sha256'] == key
             and manifest['messages_sha256'] == digest(manifest['messages']))
    meta = manifest['metadata']
    _require(_stamp(meta['generated_at']) <= now)
    context = dict(completed_at=meta['generated_at'], base_session=meta.get('base_session'),
                   expected_base_session=meta.get('expected_base_session'),
                   base_status=meta.get('base_status'), selected_kind=meta.get('selected_base_kind'),
                   selected_status=meta.get('selected_base_status'),
                   generation=meta.get('base_generation_id'), delivery_status='NOT_CHECKED')
    if not meta.get('investor_report'):
        return dict(context, status='REPORT_UNAVAILABLE'), None
    _require(meta['investor_report_directory'] == f'openings/{market}/{day}/investor-report')
    return context, (opening / 'investor-report', meta['investor_report'], manifest['messages'])


def _presentation(bundle, market, kind, day, context, ticker):
    root, receipt, messages = bundle
    # Reader-side counterpart of the writer's investor-report-v1 verifier.
    # No import of the writer's renderer or changes to acceptance policy.
    _require(receipt['version'] == 'investor-report-v1' and receipt['NO_SEND'] is True
             and receipt['market'] == market and receipt['kind'] == kind
             and receipt['generation'] == context['generation']
             and receipt['source_messages_sha256'] == digest(messages)
             and set(receipt['files']) == {'brief', 'data', 'html'}
             and _json(root / 'manifest.json') == receipt)
    bodies = {}
    for role, row in receipt['files'].items():
        name = row['path']
        _require(isinstance(name, str) and Path(name).name == name and name not in {'.', '..'})
        body = _bytes(root / name)
        _require(len(body) == row['size_bytes'] and hashlib.sha256(body).hexdigest() == row['sha256'])
        if role in ('data', 'brief'):
            bodies[role] = body
    document = json.loads(bodies['data'])
    _require(document['NO_SEND'] is True and document['market'] == market and document['kind'] == kind
             and document['generation'] == context['generation']
             and document['opening_session' if kind == 'preopen' else 'completed'] == str(day)
             and document['original_messages'] == [{k: r[k] for k in ('message_id', 'text')} for r in messages])
    rows = document['stocks']
    subjects = [r['ticker'] for r in rows]
    _require(len(set(subjects)) == len(subjects))
    msg = {r['message_id']: r['text'] for r in messages}
    _require(len(msg) == len(messages))
    result = dict(status='READY', report_verified=True, report_messages_sha256=receipt['source_messages_sha256'],
                  reference_completed_session=document['completed'], counts=document.get('counts'),
                  missing_subjects=document.get('missing_subjects'), excluded_subjects=document.get('excluded_subjects'))
    if ticker is None:
        # The frozen Telegram brief is the existing user-visible market summary.
        # Per-symbol texts are retrieved independently, not silently truncated.
        brief = bodies['brief'].decode('utf-8')
        _require(len(bodies['brief']) <= MAX_TEXT_BYTES)
        result.update(brief=brief, subjects=subjects, ticker_detail_available=True,
                      stocks=[{k:r.get(k) for k in ('ticker','name','status','axes','decision_basis_session',
                                                     'opening_assessment')} for r in rows])
        market_text = msg.get(f'MARKET_{market.upper()}')
        _require(market_text is None or len(market_text.encode('utf-8')) <= MAX_TEXT_BYTES)
        result['market_text'] = market_text
    else:
        row = next((r for r in rows if r['ticker'] == ticker), None)
        if row is None and ticker not in msg:
            return dict(result, status='NOT_INCLUDED', ticker=ticker)
        text = msg.get(ticker)
        if text is not None:
            _require(isinstance(text, str) and len(text.encode('utf-8')) <= MAX_TEXT_BYTES)
        result.update(ticker=ticker, stock_status=row.get('status') if row else None,
                      text=text, axes=row.get('axes') if row else None,
                      decision_basis_session=row.get('decision_basis_session') if row else None,
                      opening_assessment=row.get('opening_assessment') if kind == 'preopen' and row else None)
        if text is None:
            result['status'] = 'NO_STOCK_MESSAGE'
    return result


def monitoring_report(*, market, report_type, date='LATEST', ticker=None, regular_roots=None,
                      preopen_roots=None, now=None):
    """Select an exact scheduled exchange session, with no older fallback."""
    now = now or datetime.now(timezone.utc)
    if ticker is not None:
        ticker = ticker.upper()
    result = dict(market=market, report_type=report_type, requested_date=date,
                  NO_SEND=True, model_executed=False, historical_report_only=True,
                  delivery_status='NOT_CHECKED', report_verified=False)
    try:
        _require(market in ('KR','US') and report_type in ('REGULAR','PREOPEN') and now.utcoffset() is not None)
        m, kind = market.lower(), report_type.lower()
        latest = _expected(m, now)[0] if kind == 'regular' else _opening_expected(m, now)
        day = latest if date == 'LATEST' else Date.fromisoformat(date)
        _require(date == 'LATEST' or str(day) == date)
        result.update(session=str(day), latest_due_session=str(latest))
        if not is_exchange_session_date(CALENDAR[m], day):
            return dict(result, status='NOT_SCHEDULED')
        if day > latest:
            return dict(result, status='NOT_DUE')
        roots = regular_roots if kind == 'regular' else preopen_roots
        if not roots or market not in roots:
            return dict(result, status='REPORT_ROOT_UNCONFIGURED')
        try:
            root = root_path(roots[market])
        except (OSError, ValueError):
            return dict(result, status='REPORT_ROOT_UNAVAILABLE')
        context, bundle = (_regular if kind == 'regular' else _preopen)(root, m, day, now)
        result.update(context)
        if bundle is None:
            return result
        return dict(result, **_presentation(bundle, m, kind, day, context, ticker))
    except ERRORS + (RecursionError,):
        return dict(result, status='UNVERIFIED', report_verified=False)
