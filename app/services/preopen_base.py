"""Read the regular NO_SEND result without reopening Source or model plans."""
import re
from dataclasses import dataclass, field
from functools import cached_property
from datetime import date, datetime
from pathlib import Path

from app.services.market_session import is_exchange_session_date
from app.services.monitoring_summary import OMISSION_STATUSES, SUMMARY_PRESENTATIONS, telegram_message_parts, verify_summary_message
from app.services.research_artifact_budget import plain_path
from app.services.research_no_send_run import PARTIAL, TERMINAL
from app.services.unified_run_artifacts import load_json
from app.services.unified_snapshot_contract import digest

EXCHANGES = {'kr': 'XKRX', 'us': 'XNYS'}
ACCEPTED = {TERMINAL: 'COMPLETE', PARTIAL: 'PARTIAL'}


@dataclass(frozen=True)
class PreopenBase:
    expected_session: date
    status: str
    session: date | None = None
    messages: tuple[dict, ...] = ()
    rows: tuple[dict, ...] = ()
    cutoff: datetime | None = None
    completed_at: datetime | None = None
    generation_id: str | None = None
    messages_sha256: str | None = None
    source_generation_id: str | None = None
    subjects: tuple[str, ...] = ()
    code_commit: str | None = None

    terminal: dict = field(default_factory=dict, repr=False, compare=False)
    consumer_dir: Path | None = None
    # The expected scheduled cycle and the selected analysis are separate facts.
    # In particular, a valid backfill never rewrites the original FAILED cycle.
    selected_status: str | None = None
    selected_kind: str = 'NONE'
    selection_reason: str | None = None
    selection_diagnostics: tuple[dict, ...] = ()
    lookup_rows: tuple[dict, ...] = ()
    lookup_source: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def expected_cycle_status(self):
        return self.status

    @property
    def omitted(self):
        return self.terminal.get('unissued', {})

    @property
    def snapshot_pin(self):
        pins = {m.get('snapshot_sha256') for m in self.messages}
        if len(pins) != 1:
            raise ValueError('preopen_snapshot_binding')
        pin = pins.pop()
        if not isinstance(pin, str) or not re.fullmatch(r'[a-f0-9]{64}', pin):
            raise ValueError('preopen_snapshot_pin')
        return pin

    @cached_property
    def _original_snapshot(self):
        if not self.is_current or self.consumer_dir is None or not self.messages:
            raise ValueError('preopen_current_snapshot_required')
        pin = self.snapshot_pin
        return verified_source_snapshot(self.consumer_dir, pin, self.terminal['child_binding'], self.subjects)

    def source_snapshot(self):
        return self._original_snapshot

    def query_rows(self):
        from app.services.preopen_roster import query_rows
        return query_rows(self)

    @property
    def is_current(self):
        selected = self.selected_status if self.selected_kind == 'REGULAR_BACKFILL' else self.status
        return self.session == self.expected_session and selected in ACCEPTED.values()


def verified_source_snapshot(consumer_dir, pin, binding, subjects):
    if not isinstance(pin, str) or not re.fullmatch(r'[a-f0-9]{64}', pin):
        raise ValueError('preopen_snapshot_pin')
    snapshot = load_json(plain_path(consumer_dir / 'snapshots' / (pin + '.json')))
    collection = snapshot['collection']
    if (digest(snapshot) != pin or snapshot['child_binding'] != binding
            or collection['market'] != binding['market']
            or collection['production_envelope']['generation_id'] != binding['run_id']
            or tuple(collection['production_envelope']['subjects']) != tuple(subjects)
            or collection['monitoring_input']['source_generation_id'] != binding['source_generation']
            or digest(collection['monitoring_input']) != binding['consumed_source_sha256']):
        raise ValueError('preopen_source_snapshot_drift')
    return snapshot


def _timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError('preopen_base_unzoned_timestamp')
    return result


def _regular_result(directory, market, session, *, as_of=None):
    """Only the outer terminal establishes that the scheduled cycle finished."""
    try:
        terminal = plain_path(directory / 'terminal.json')
        intent_path = plain_path(directory / 'intent.json')
        if not terminal.exists():
            return ('FAILED' if (directory / 'STOP').exists() else
                    'IN_PROGRESS' if intent_path.exists() else 'MISSING'), {}
        result = load_json(terminal)
        status = result['status']
        intent = load_json(intent_path)
        if (intent['market'], intent['session']) != (market, session.isoformat()) or 'one_shot_tag' in intent:
            return 'CORRUPT', {}
        if status in {'FAILED_NO_SEND', 'STOPPED_NO_SEND', 'STOPPED', 'FAILED'}:
            if as_of is not None:
                for finished in (result.get('completed_at'), (result.get('first_failure') or {}).get('at')):
                    if finished is not None:
                        _available_at(dict(completed_at=_timestamp(finished)), as_of)
            return 'FAILED', {}
        if status not in ACCEPTED:
            return 'CORRUPT', {}
        verified = _verified(result, intent, market, session)
        _available_at(verified, as_of)
        return ACCEPTED[status], dict(**verified, terminal=result,
            consumer_dir=directory / 'results' / 'unified-snapshot-runs' / verified['generation_id'])
    except ValueError as exc:
        return ('NOT_AVAILABLE_AT_OPENING' if str(exc) == 'preopen_base_not_available_at_opening' else 'CORRUPT'), {}
    except (OSError, KeyError, TypeError, AttributeError, OverflowError):
        return 'CORRUPT', {}


def _available_at(verified, as_of):
    if as_of is not None:
        if as_of.utcoffset() is None:
            raise ValueError('preopen_base_unzoned_as_of')
        if any(value is not None and value > as_of for value in (
                verified.get('cutoff'), verified.get('completed_at'))):
            raise ValueError('preopen_base_not_available_at_opening')


def _verified(result, intent, market, session, *, expected_run=None):
    binding = result['child_binding']
    run = expected_run or f'local-{market}-{session.isoformat()}'
    cutoff = _timestamp(binding['cutoff'])
    finished = _timestamp(result['completed_at']) if result.get('completed_at') is not None else None
    source_gen, generation = binding['source_generation'], binding['run_id']
    expected = binding['message_ids']
    messages = result['messages']
    omitted = result.get('unissued', {})
    market_id, summary_id = f'MARKET_{market.upper()}', f'SUMMARY_{market.upper()}'
    has_summary = binding.get('include_summary') is True
    if ('summary_presentation_version' in binding
            and (not has_summary or binding['summary_presentation_version'] not in SUMMARY_PRESENTATIONS)):
        raise ValueError('preopen_summary_presentation_binding_drift')
    headers = [market_id, summary_id] if has_summary else [market_id]
    subjects = tuple(expected[len(headers):])
    if (binding['market'] != market or generation != run + '-consumer' or source_gen != run + '-source'
            or (finished is not None and finished < cutoff)
            or result['normal_messages_sent'] is not False
            or result['failure_notifications_sent'] is not False
            or expected[:len(headers)] != headers or set(headers) & set(subjects)
            or len(set(subjects)) != len(subjects) or not subjects
            or bool(omitted) != (result['status'] == PARTIAL) or set(omitted) - set(subjects)
            or any(r['status'] not in OMISSION_STATUSES for r in omitted.values())
            or [m['message_id'] for m in messages] != [m for m in expected if m not in omitted]
            or digest(messages) != result['messages_sha256']
            or any(m['NO_SEND'] is not True or m['generation_id'] != generation
                   or not isinstance(m['text'], str) or not m['text'] or not m['plan_sha256']
                   for m in messages)):
        raise ValueError('preopen_base_terminal_binding_drift')
    if has_summary:
        verify_summary_message(messages=messages, market=market, subjects=subjects, omitted=omitted,
            expected_cutoff=binding['cutoff'], expected_generation=generation,
            expected_completed=session.isoformat(), expected_presentation=binding.get('summary_presentation_version'))
        if ('summary_presentation_version' in binding
                and messages[1].get('telegram_parts') != telegram_message_parts(messages[1])):
            raise ValueError('preopen_summary_partition_drift')
        rows = tuple(_eligible_projection(row, market, session) for row in messages[1]['summary_binding']['rows'])
    else:
        # Only structured identities and dispositions survive in pre-Summary terminals.
        emitted = {m['message_id']: m for m in messages}
        rows = tuple(dict(ticker=ticker, status=(omitted[ticker]['status'] if ticker in omitted else
            'UNKNOWN_LIMIT' if emitted[ticker].get('decision_mode') == 'UNKNOWN_LIMIT' else 'LEGACY'))
            for ticker in subjects)
    limits = set(binding.get('limitation_subjects', ())) - set(omitted)
    if limits != {row['ticker'] for row in rows if row['status'] == 'UNKNOWN_LIMIT'}:
        raise ValueError('preopen_base_limitation_binding_drift')
    return dict(session=session, messages=tuple(messages), rows=rows, cutoff=cutoff,
        completed_at=finished, generation_id=generation, messages_sha256=result['messages_sha256'],
        source_generation_id=source_gen, subjects=subjects, code_commit=intent['code_commit'])


def _eligible_projection(row, market, session):
    """A bad optional stock projection cannot replace the verified original row."""
    preopen = row.get('preopen')
    if preopen is None:
        return row
    if isinstance(preopen, dict):
        security = preopen.get('security')
        if (preopen.get('market') == market and preopen.get('close_session') in (None, session.isoformat())
                and (security is None or isinstance(security, dict) and security.get('ticker') == row['ticker']
                     and security.get('canonical_security_id') == preopen.get('security_id'))):
            return row
    return {key: value for key, value in row.items() if key != 'preopen'}


def read_preopen_base(run_root: Path, market: str, base_session: date, *, allow_reference=True,
                      as_of=None) -> PreopenBase:
    root = plain_path(run_root)
    if as_of is not None and as_of.utcoffset() is None:
        raise ValueError('preopen_base_unzoned_as_of')
    prefix = market + '-'
    directory = root / (prefix + base_session.isoformat())
    status, result = _regular_result(directory, market, base_session, as_of=as_of)
    if status == 'COMPLETE' and result:
        return PreopenBase(base_session, status, **result, selected_status=status,
                           selected_kind='REGULAR', selection_reason='CURRENT_REGULAR_COMPLETE')
    from app.services.preopen_backfill import select_backfill, failed_source_lookup, historical_backfill_sessions
    if status in {'FAILED', 'PARTIAL', 'MISSING'}:
        backfill, diagnostics = select_backfill(root, market, base_session, directory, as_of=as_of)
    else:
        backfill, diagnostics = {}, ()
        if status == 'NOT_AVAILABLE_AT_OPENING':
            diagnostics = (dict(kind='CURRENT_REGULAR', status='UNAVAILABLE',
                                reason='preopen_base_not_available_at_opening'),)
    if backfill:
        return PreopenBase(base_session, status, **backfill, selected_status='COMPLETE',
            selected_kind='REGULAR_BACKFILL', selection_reason='CURRENT_REGISTERED_BACKFILL_COMPLETE',
            selection_diagnostics=diagnostics)
    if result:
        return PreopenBase(base_session, status, **result, selected_status=status,
            selected_kind='REGULAR', selection_reason='CURRENT_REGULAR_PARTIAL',
            selection_diagnostics=diagnostics)
    lookup, provenance, lookup_diagnostics = failed_source_lookup(directory, market, base_session, as_of=as_of)
    diagnostics += lookup_diagnostics
    extra = dict(lookup_rows=lookup, lookup_source=provenance, selection_diagnostics=diagnostics)
    if not allow_reference:
        return PreopenBase(base_session, status, selection_reason='NO_ACCEPTED_CURRENT_BASE', **extra)
    older = set()
    for path in root.glob(prefix + '????-??-??'):
        key = path.name.removeprefix(prefix)
        try:
            day = date.fromisoformat(key)
        except ValueError:
            continue
        if day < base_session and day.isoformat() == key:
            older.add(day)
    older.update(historical_backfill_sessions(root, market, base_session, as_of=as_of))
    for day in sorted(older, reverse=True):
        if not is_exchange_session_date(EXCHANGES[market], day):
            continue
        prior_directory = root / (prefix + day.isoformat())
        prior_status, result = _regular_result(prior_directory, market, day, as_of=as_of)
        if prior_status in {'FAILED', 'PARTIAL', 'MISSING'}:
            prior_backfill, prior_diagnostics = select_backfill(root, market, day, prior_directory, as_of=as_of)
            extra['selection_diagnostics'] += tuple(dict(d, reference_session=day.isoformat())
                                                     for d in prior_diagnostics)
            if prior_backfill:
                # Historical decisions are reference only. Never pass their
                # roster into lookup_rows or make is_current true.
                return PreopenBase(base_session, status, **prior_backfill, selected_status='COMPLETE',
                    selected_kind='HISTORICAL_REGULAR_BACKFILL',
                    selection_reason='CURRENT_BASE_UNAVAILABLE_REFERENCE_ONLY', **extra)
        if result:
            return PreopenBase(base_session, status, **result, selected_status=prior_status,
                selected_kind='HISTORICAL_REGULAR', selection_reason='CURRENT_BASE_UNAVAILABLE_REFERENCE_ONLY', **extra)
    return PreopenBase(base_session, status, selection_reason='NO_ACCEPTED_BASE', **extra)
