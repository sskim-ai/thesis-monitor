"""Read-only admission of completed, registered regular backfills.

This module grants neither Source nor model execution. It reads only the
scheduled run root, preserves failed terminals, and rejects private recoveries.
"""
import re
from datetime import date
from zoneinfo import ZoneInfo

from app.services.preopen_base import (
    PreopenBase, _available_at, _timestamp, _verified, verified_source_snapshot,
)
from app.services.preopen_roster import _lookup, roster_projection
from app.services.research_artifact_budget import plain_path
from app.services.research_no_send_run import TERMINAL
from app.services.unified_run_artifacts import load_json
from app.services.unified_snapshot_contract import digest


_HASH = re.compile(r'[a-f0-9]{64}')
_CODE = re.compile(r'[a-f0-9]{40}')
_FAILED = {'FAILED_NO_SEND', 'STOPPED_NO_SEND', 'STOPPED', 'FAILED'}
_KST = ZoneInfo('Asia/Seoul')


def _local_intent(intent, market, session):
    if (intent.get('basis') != 'LOCAL_OPERATOR_SCHEDULED_NO_SEND'
            or (intent.get('market'), intent.get('session')) != (market, session.isoformat())
            or intent.get('normal_messages_sent') is not False
            or intent.get('consent_basis') != 'LOCAL_USER_MANAGED_CONFIGURATION_NOT_EXTERNAL_OR_DAILY_HUMAN_SIGNATURE'
            or not _HASH.fullmatch(intent.get('configuration_sha256') or '')
            or not _CODE.fullmatch(intent.get('code_commit') or '')):
        raise ValueError('preopen_local_regular_provenance_gap')


def _subjects(binding, market):
    messages = binding['message_ids']
    subjects = tuple(messages[2:])
    if (binding.get('include_summary') is not True or binding.get('market') != market
            or messages[:2] != [f'MARKET_{market.upper()}', f'SUMMARY_{market.upper()}']
            or not subjects or len(set(subjects)) != len(subjects)
            or any(not isinstance(t, str) or not t for t in subjects)):
        raise ValueError('preopen_registered_cohort_gap')
    for key in ('consumed_source_sha256', 'cohort_sha256', 'plan_sha256', 'source_relationship_sha256'):
        if not _HASH.fullmatch(binding.get(key) or ''):
            raise ValueError('preopen_registered_source_binding_gap')
    return subjects


def _expected_subjects(directory, market, session):
    """An available current cycle limits backfill membership; it is not overwritten."""
    terminal = plain_path(directory / 'terminal.json')
    if not terminal.exists():
        return None
    intent = load_json(plain_path(directory / 'intent.json'))
    _local_intent(intent, market, session)
    if (intent.get('market'), intent.get('session')) != (market, session.isoformat()) or 'one_shot_tag' in intent:
        raise ValueError('preopen_expected_regular_identity_gap')
    result = load_json(terminal)
    binding = result.get('child_binding')
    return _subjects(binding, market) if binding else None


def _registration(directory, intent, market, subjects, cutoff):
    audit = load_json(plain_path(directory / 'registration-eligibility.json'))
    selected = audit['markets'][market]
    by_id = {r['ticker']: r for r in audit['subjects']}
    if (audit.get('contract') != 'canonical-registration-eligibility-audit-v1'
            or len(by_id) != len(audit['subjects'])
            or set(audit['approval_subjects']) != set(subjects)
            or set(selected['eligible']) != set(subjects) or set(selected['requested']) != set(subjects)
            or selected['excluded'] or selected['scope_denials']
            or intent.get('roster_subject_count') != len(subjects)
            or audit.get('private_thesis_exported') is not False
            or audit.get('source_or_economic_grant') is not False
            or not _HASH.fullmatch(audit.get('capture_receipt_sha256') or '')
            or not _HASH.fullmatch(audit.get('original_rows_sha256') or '')
            or _timestamp(audit['captured_at']) > cutoff):
        raise ValueError('preopen_backfill_registration_gap')
    for ticker in subjects:
        row = by_id[ticker]
        if (row.get('canonical_eligible') is not True or row.get('detected_market') != market
                or row.get('requested') is not True or row.get('requested_markets') != [market]
                or row.get('scope_denials') or row.get('excluded_reasons')):
            raise ValueError('preopen_backfill_registration_subject_gap')
    return audit


def _candidate(directory, market, session, expected_subjects, *, as_of):
    directory = plain_path(directory)
    intent = load_json(plain_path(directory / 'intent.json'))
    _local_intent(intent, market, session)
    tag, scheduled_date = intent.get('one_shot_tag'), intent.get('one_shot_date')
    if (not isinstance(tag, str) or not re.fullmatch(rf'{market}-[0-9]{{8}}-[a-z0-9]{{8}}', tag)
            or directory.name != tag or directory.parent.name != scheduled_date
            or tag.split('-')[1] != date.fromisoformat(scheduled_date).strftime('%Y%m%d')
            or date.fromisoformat(scheduled_date) < session
            or intent.get('max_http_basis') != 'PENDING_FROZEN_SOURCE_PLAN'):
        raise ValueError('preopen_backfill_scheduled_scope_gap')
    result = load_json(plain_path(directory / 'terminal.json'))
    if result.get('status') != TERMINAL or (directory / 'STOP').exists():
        raise ValueError('preopen_backfill_not_complete')
    run = f'local-{market}-{session.isoformat()}-once-{tag}'
    verified = _verified(result, intent, market, session, expected_run=run)
    if verified['completed_at'] is None:
        raise ValueError('preopen_backfill_completion_time_gap')
    _available_at(verified, as_of)
    binding = result['child_binding']
    subjects = _subjects(binding, market)
    if expected_subjects is not None and set(subjects) != set(expected_subjects):
        raise ValueError('preopen_backfill_current_cohort_mismatch')
    if verified['cutoff'].astimezone(_KST).date().isoformat() != scheduled_date:
        raise ValueError('preopen_backfill_source_date_gap')
    _registration(directory, intent, market, subjects, verified['cutoff'])
    consumer_dir = directory / 'results' / 'unified-snapshot-runs' / verified['generation_id']
    inner = load_json(plain_path(consumer_dir / 'terminal.json'))
    if any(inner.get(key) != result.get(key) for key in (
            'status', 'messages', 'messages_sha256', 'child_binding', 'completed_at',
            'normal_messages_sent', 'failure_notifications_sent', 'preopen_roster', 'unissued')):
        raise ValueError('preopen_backfill_consumer_terminal_drift')
    base = PreopenBase(session, 'COMPLETE', **verified, terminal=result, consumer_dir=consumer_dir)
    # Require actual immutable Source bytes, not just a self-reported PASS or a
    # redacted export with its old pin retained. This reads no supplier or DB.
    snapshot = verified_source_snapshot(consumer_dir, base.snapshot_pin, binding, subjects)
    projected = roster_projection(snapshot, base.snapshot_pin)
    saved = result.get('preopen_roster')
    if saved is None or saved != projected:
        raise ValueError('preopen_backfill_roster_projection_drift')
    return dict(**verified, terminal=result, consumer_dir=consumer_dir)


def historical_backfill_sessions(root, market, base_session, *, as_of=None):
    """Discover dates only; select_backfill still owns every admission check."""
    try:
        once_root = plain_path(root / 'one-shot')
    except (OSError, ValueError):
        return set()
    if not once_root.exists():
        return set()
    sessions = set()
    for day_dir in sorted(once_root.glob('????-??-??')):
        try:
            scheduled = date.fromisoformat(day_dir.name)
            if as_of is not None and scheduled > as_of.astimezone(_KST).date():
                continue
            plain_path(day_dir)
        except (OSError, ValueError):
            continue
        for directory in sorted(day_dir.glob(f'{market}-*')):
            try:
                intent = load_json(plain_path(directory / 'intent.json'))
                day = date.fromisoformat(intent['session'])
                if day < base_session and day <= scheduled:
                    _local_intent(intent, market, day)
                    sessions.add(day)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                continue
    return sessions


def select_backfill(root, market, session, expected_directory, *, as_of=None):
    candidates, diagnostics = [], []
    try:
        once_root = plain_path(root / 'one-shot')
    except (OSError, ValueError):
        return {}, (dict(kind='REGULAR_BACKFILL', status='REJECTED',
                         reason='preopen_backfill_unsafe_root'),)
    if not once_root.exists():
        return {}, ()
    try:
        expected_subjects = _expected_subjects(expected_directory, market, session)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}, (dict(kind='REGULAR_BACKFILL', status='REJECTED',
                         reason='preopen_expected_regular_identity_gap'),)
    # Inspect only the scheduled date directories that can contain this session.
    # No recursive walk of private research, recovery folders or arbitrary files.
    for day_dir in sorted(once_root.glob('????-??-??')):
        try:
            day = date.fromisoformat(day_dir.name)
            if day < session or as_of is not None and day > as_of.astimezone(_KST).date():
                continue
            plain_path(day_dir)
        except (ValueError, OSError):
            continue
        for directory in sorted(day_dir.glob(f'{market}-*')):
            try:
                intent = load_json(plain_path(directory / 'intent.json'))
                if (intent.get('market'), intent.get('session')) != (market, session.isoformat()):
                    continue
                candidate = _candidate(directory, market, session, expected_subjects, as_of=as_of)
                candidates.append(candidate)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('preopen_') else 'preopen_backfill_artifact_unavailable'
                diagnostics.append(dict(kind='REGULAR_BACKFILL', candidate=directory.name,
                                        status='REJECTED', reason=reason))
    if len(candidates) == 1:
        return candidates[0], tuple(diagnostics)
    if len(candidates) > 1:
        diagnostics.append(dict(kind='REGULAR_BACKFILL', status='REJECTED', reason='preopen_backfill_multiple_complete_candidates'))
    return {}, tuple(diagnostics)


def failed_identity_reference(directory, market, session, code_commit):
    """Pin only the existing scheduled registration and collection seal on a Source failure."""
    from app.services.unified_run_artifacts import sha256_bytes
    run = f'local-{market}-{session}'
    diag = load_json(plain_path(directory / 'failure-diagnostic.json'))
    if (directory.name != f'{market}-{session}' or diag.get('stage') != 'SOURCE_POST_COLLECTION'
            or diag.get('NO_SEND') is not True or diag.get('recorded_before_owner_cleanup') is not True
            or diag.get('market') != market or diag.get('target_session') != str(session)
            or diag.get('source_generation') != run + '-source' or diag.get('code_commit') != code_commit
            or diag.get('source_custody') or (directory / 'STOP').exists()):
        return None
    return dict(registration_sha256=sha256_bytes(plain_path(directory/'registration-eligibility.json').read_bytes()),
                seal_sha256=sha256_bytes(plain_path(directory/'source-seal.json').read_bytes()))


def _failed_identity_lookup(directory, market, session, intent, result, as_of):
    """No Consumer snapshot exists. Use only separately verified registered identities.

    No price, prior publication check, Source approval or financial observation
    can be recovered here. The opening still requires current ACTIVE membership.
    """
    from app.services.unified_run_artifacts import sha256_bytes
    import json
    run = f'local-{market}-{session}'
    generation = run + '-source'
    reference = failed_identity_reference(directory, market, session, intent['code_commit'])
    if (not reference or result.get('opening_identity') != reference
            or result['status'] != 'STOPPED_NO_SEND' or 'child_binding' in result or 'preopen_roster' in result
            or intent.get('max_http_basis') != 'PENDING_FROZEN_SOURCE_PLAN'
            or (directory/'results'/'unified-snapshot-runs'/(run+'-consumer')).exists()):
        raise ValueError('preopen_failed_identity_scope_gap')
    finished = _timestamp(result['completed_at'])
    _available_at(dict(completed_at=finished), as_of)
    seal = load_json(plain_path(directory/'source-seal.json'))
    name = 'production-frozen-source-plan.json'
    body = plain_path(directory/'source'/name).read_bytes()
    if (seal.get('contract') != 'production-source-collection-seal-v1'
            or seal['receipt_sha256'] != digest({k:v for k,v in seal.items() if k != 'receipt_sha256'})
            or seal['generation_id'] != generation or seal['slot_dispositions']['status'] != 'PASS'
            or seal['slot_dispositions']['generation_id'] != generation
            or seal['model_calls_before_seal'] != 0 or seal['value_qualification_claimed'] is not False
            or seal['files'][name] != dict(bytes=len(body), sha256=sha256_bytes(body))):
        raise ValueError('preopen_failed_identity_seal_gap')
    frozen = json.loads(body)
    plan = frozen['plan']
    cutoff = _timestamp(frozen['frozen_at'])
    subjects = tuple(plan['subjects'])
    if (seal['source_plan_sha256'] != digest(frozen) or not subjects or len(set(subjects)) != len(subjects)
            or frozen['master_id'] != run or frozen['selected_market'] != market
            or frozen['sessions'] != {market: str(session)} or frozen['generation_id'] != generation
            or plan['market'] != market or plan['generation_id'] != generation
            or plan['code_sha'] != intent['code_commit'] or _timestamp(plan['frozen_at']) != cutoff
            or cutoff > finished or frozen['financial_use_granted'] is not False):
        raise ValueError('preopen_failed_identity_plan_gap')
    audit = _registration(directory, intent, market, subjects, cutoff)
    if _timestamp(audit['captured_at']) != cutoff or len(audit['subjects']) != len(subjects):
        raise ValueError('preopen_failed_identity_capture_gap')
    pins = {row['ticker']:row['original_record_hashes']['securitymaster'] for row in audit['subjects']}
    reads = {read['subject']:read for read in frozen['news_reads']}
    if set(reads) != set(subjects) or len(reads) != len(frozen['news_reads']):
        raise ValueError('preopen_failed_identity_subject_gap')
    rows = []
    for ticker in subjects:
        read = reads[ticker]
        security = read['security']
        if (read['run_id'] != generation or read['market'] != market
                or read['provider'] != {'kr':'naver_news','us':'google_news_rss'}[market]
                or digest(security) != pins[ticker]):
            raise ValueError('preopen_failed_identity_security_drift')
        row = _lookup(ticker, dict(security=security))
        if 'preopen' not in row:
            raise ValueError('preopen_failed_identity_missing')
        rows.append(row)
    return tuple(rows), dict(kind='CURRENT_REGISTRATION_IDENTITY_ONLY', market=market,
        session=str(session), source_generation=generation, registration_sha256=reference['registration_sha256'],
        decision_authority=False, source_accepted=False), ()


def failed_source_lookup(directory, market, session, *, as_of=None):
    """Lookup-only recovery from the failed *current* scheduled Source snapshot."""
    if not (directory / 'terminal.json').exists():
        return (), {}, ()
    try:
        intent = load_json(plain_path(directory / 'intent.json'))
        result = load_json(plain_path(directory / 'terminal.json'))
        if result.get('status') not in _FAILED:
            return (), {}, ()
        _local_intent(intent, market, session)
        if ('one_shot_tag' in intent or result.get('normal_messages_sent') is not False
                or result.get('failure_notifications_sent') is not False):
            raise ValueError('preopen_failed_lookup_regular_scope_gap')
        if 'opening_identity' in result:
            return _failed_identity_lookup(directory, market, session, intent, result, as_of)
        binding = result['child_binding']
        subjects = _subjects(binding, market)
        run = f'local-{market}-{session.isoformat()}'
        if binding.get('run_id') != run + '-consumer' or binding.get('source_generation') != run + '-source':
            raise ValueError('preopen_failed_lookup_generation_gap')
        cutoff = _timestamp(binding['cutoff'])
        _available_at(dict(cutoff=cutoff), as_of)
        # Source may predate opening while its eventual failure does not. Do
        # not reconstruct knowledge from a later terminal into an earlier run.
        for finished in (result.get('completed_at'), (result.get('first_failure') or {}).get('at')):
            if finished is not None:
                _available_at(dict(completed_at=_timestamp(finished)), as_of)
        record = result['preopen_roster']
        consumer_dir = directory / 'results' / 'unified-snapshot-runs' / binding['run_id']
        snapshot = verified_source_snapshot(consumer_dir, record['snapshot_sha256'], binding, subjects)
        projected = roster_projection(snapshot, record['snapshot_sha256'])
        if record != projected:
            raise ValueError('preopen_failed_lookup_roster_drift')
        rows = tuple(_lookup(row['ticker'], row.get('preopen') or {}) for row in record['rows'])
        provenance = dict(kind='CURRENT_REGULAR_SOURCE_ONLY', market=market, session=session.isoformat(),
            generation=binding['run_id'], source_generation=binding['source_generation'],
            snapshot_sha256=record['snapshot_sha256'], roster_sha256=record['sha256'],
            consumed_source_sha256=binding['consumed_source_sha256'], source_cutoff=binding['cutoff'],
            decision_authority=False)
        return rows, provenance, ()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('preopen_') else 'preopen_failed_lookup_artifact_unavailable'
        return (), {}, (dict(kind='CURRENT_REGULAR_SOURCE_ONLY', status='UNAVAILABLE', reason=reason),)
