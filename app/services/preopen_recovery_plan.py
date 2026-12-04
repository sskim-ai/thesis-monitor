"""Read-only earliest-stage recovery diagnosis; never an execution permission.

The existing opening executor owns saved B2 requests only. Upstream omissions
remain visible until a separate, immutable continuation owner can bind accepted
stages and a new ModelPlan. Time arithmetic must not invent that authority.
"""
from datetime import datetime

from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V2

STAGES = ('CORE', 'A', 'B', 'B2')
CONTINUATION_UNAVAILABLE = 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'
NO_SAVED_REQUEST = 'B2_CONTINUATION_ADMISSION_UNAVAILABLE'
WORKER_CLEANUP_SECONDS = 30
INTERVAL_SECONDS = 15


def earliest_stage(omission):
    status = omission.get('status', '')
    for stage in STAGES:
        if status in {stage+'_UNISSUED_TIMEOUT', stage+'_NOT_ATTEMPTED_DEADLINE',
                      stage+'_NOT_ATTEMPTED_BUDGET'}:
            return stage
    if status in {'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'}:
        return 'CORE'
    return None


def _upstream(base, ticker, stage):
    """Audit saved rows only. This does not construct a native Source owner."""
    from app.services.stock_render_context import _stage_response

    upstream = ('MARKET', *STAGES[:STAGES.index(stage)])
    rows = []
    for name in upstream:
        try:
            response = _stage_response(base.consumer_dir, base.terminal, name, base.snapshot_pin)
            if name != 'MARKET':
                matched = [r for r in response['output']['rows'] if ticker in r['subjects']]
                if len(matched) != 1:
                    raise ValueError('upstream_subject_not_accepted')
            rows.append(dict(stage=name, status='BOUND_SAVED_STAGE', response_sha256=digest(response)))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            rows.append(dict(stage=name, status='SAVED_STAGE_UNAVAILABLE_OR_UNVERIFIED'))
    return rows


def recovery_eligibility(base, window, *, now=None):
    """Report all omitted subjects and bounded sequential work within the opening.

    Budgets for CORE/A/B are conservative reservations for a hypothetical new
    continuation, not a promise that a render will finish or a runnable plan.
    Saved B2 uses its separately verified request's immutable timeout at dispatch.
    """
    observed = now if now is not None else getattr(window, 'collection_start', None)
    end = window.collection_end
    if (not isinstance(end, datetime) or end.utcoffset() is None
            or observed is not None and (not isinstance(observed, datetime) or observed.utcoffset() is None)):
        raise ValueError('preopen_recovery_aware_clock_required')
    available = max(0., (end-observed).total_seconds()) if observed is not None else None
    delivery = getattr(window, 'delivery_end', None)
    finalization = max(0., (delivery-end).total_seconds()) if delivery is not None else None
    limited = set(base.terminal.get('child_binding', {}).get('limitation_subjects', ()))
    rows = {}
    for ticker in base.subjects:
        omission = base.omitted.get(ticker, {})
        stage = earliest_stage(omission)
        if stage is None or ticker in limited:
            continue
        remaining = list(STAGES[STAGES.index(stage):])
        count = len(remaining)
        worker = SOL_HIGH_V2.timeout_seconds + WORKER_CLEANUP_SECONDS
        first = count*worker + max(0, count-1)*INTERVAL_SECONDS
        maximum_calls = count*3
        maximum = maximum_calls*worker + max(0, maximum_calls-1)*INTERVAL_SECONDS
        reasons = []
        if stage != 'B2':
            reasons.append(CONTINUATION_UNAVAILABLE)
        elif omission['status'] != 'B2_UNISSUED_TIMEOUT':
            reasons.append(NO_SAVED_REQUEST)
        else:
            reasons.append('SAVED_B2_CONTEXT_REQUIRES_EXISTING_ADMISSION')
        saved = _upstream(base, ticker, stage) if stage != 'B2' else []
        if any(row['status'] != 'BOUND_SAVED_STAGE' for row in saved):
            reasons.append('UPSTREAM_ACCEPTED_STAGE_UNAVAILABLE_OR_UNVERIFIED')
        if available is not None and available < first:
            reasons.append('INSUFFICIENT_PREPARATION_WINDOW')
        rows[ticker] = dict(earliest_missing_stage=stage, original_status=omission['status'],
            remaining_stages=remaining, dispatch_authorized=False,
            executor='SAVED_B2_ONLY' if stage == 'B2' and omission['status'] == 'B2_UNISSUED_TIMEOUT' else 'UNAVAILABLE',
            reason_codes=reasons, saved_upstream=saved,
            reservation=dict(scope='HYPOTHETICAL_NEW_CONTINUATION_NOT_EXECUTION_AUTHORITY',
                profile=SOL_HIGH_V2.contract, attempt_timeout_seconds=SOL_HIGH_V2.timeout_seconds,
                cleanup_seconds=WORKER_CLEANUP_SECONDS, inter_call_seconds=INTERVAL_SECONDS,
                initial_calls=count, maximum_calls=maximum_calls,
                initial_seconds=first, maximum_seconds=maximum,
                fits_initial_window=available >= first if available is not None else None,
                saved_b2_requires_original_timeout=stage == 'B2'))
    result = dict(contract='preopen-recovery-eligibility-v1', read_only=True, dispatch_authorized=False,
        base_terminal_sha256=digest(base.terminal), collection_end=end.isoformat(),
        evaluated_at=observed.isoformat() if observed is not None else None,
        remaining_collection_seconds=available, reserved_post_collection_finalization_seconds=finalization,
        collection_deadline_extended=False, subjects=rows)
    return dict(result, receipt_sha256=digest(result))
