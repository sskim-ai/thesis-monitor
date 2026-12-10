"""Read-only earliest-stage recovery diagnosis; never an execution permission.

The existing opening executor owns saved B2 requests only. Upstream omissions
remain visible until a separate, immutable continuation owner can bind accepted
stages and a new ModelPlan. Time arithmetic must not invent that authority.
"""
from datetime import datetime

from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V2
from app.services.analysis_topology import LEGACY, INTEGRATED, BUSINESS, DECISION, model_stages
from app.services.analysis_execution_policy import runtime_policy_for_profile

STAGES = ('CORE', 'A', 'B', 'B2')
CONTINUATION_UNAVAILABLE = 'EARLIER_STAGE_CONTINUATION_UNAVAILABLE'
NO_SAVED_REQUEST = 'B2_CONTINUATION_ADMISSION_UNAVAILABLE'
INTEGRATED_CONTINUATION_UNAVAILABLE = 'INTEGRATED_CONTINUATION_UNAVAILABLE'


def earliest_stage(omission, *, topology=LEGACY, retry_binding=None):
    status = omission.get('status', '')
    if topology == INTEGRATED:
        # The historical B2 status spelling is never evidence of a B2 call.
        # A bound integrated slot gives the actual model stage when available.
        stages = (BUSINESS, DECISION)
        suffixes = ('UNISSUED_TIMEOUT', 'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET',
                    'SEMANTIC_REJECTED', 'RESPONSE_FORM_FAILURE', 'PROVIDER_SCHEMA_FAILURE')
        named = next((stage for stage in stages
                      if status in {stage + '_' + suffix for suffix in suffixes}), None)
        slot = omission.get('slot_id')
        bound = (retry_binding or {}).get('slot_stages', {}).get(slot)
        recovery = (retry_binding or {}).get('core_recovery_slots', {}).get(slot)
        if recovery:
            bound = BUSINESS
        if bound in stages and (named is not None or status in {
                'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET',
                *('B2_' + suffix for suffix in suffixes)}):
            if named is not None and bound != named:
                raise ValueError('preopen_omission_stage_binding_mismatch')
            return bound
        if named is not None:
            return named
        if status in {'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'}:
            return BUSINESS
        # Compatibility labels are diagnostic only, even if slot metadata was
        # not retained. prepare_supplement independently excludes this topology.
        if status in {'B2_' + suffix for suffix in suffixes}:
            return DECISION
        return None
    model_stages(topology)
    for stage in STAGES:
        if status in {stage+'_UNISSUED_TIMEOUT', stage+'_NOT_ATTEMPTED_DEADLINE',
                      stage+'_NOT_ATTEMPTED_BUDGET'}:
            return stage
    if status in {'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'}:
        return 'CORE'
    return None


def _upstream(base, ticker, stage, *, stages=STAGES):
    """Audit saved rows only. This does not construct a native Source owner."""
    from app.services.stock_render_context import _stage_response

    upstream = ('MARKET', *stages[:stages.index(stage)])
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
    topology = base.terminal.get('child_binding', {}).get('analysis_topology', LEGACY)
    stages = model_stages(topology)[1:]
    binding = base.terminal.get('model_acceptances', {}).get('b2_retry_policy') or {}
    if not isinstance(binding, dict):
        binding = {}  # Older display-only terminals may retain the policy name.
    declared = binding.get('execution_profile')
    runtime = (runtime_policy_for_profile(declared) if declared else
               runtime_policy_for_profile(SOL_HIGH_V2) if topology == LEGACY else None)
    limited = set(base.terminal.get('child_binding', {}).get('limitation_subjects', ()))
    rows = {}
    for ticker in base.subjects:
        omission = base.omitted.get(ticker, {})
        stage = earliest_stage(omission, topology=topology, retry_binding=binding)
        if stage is None or ticker in limited:
            continue
        remaining = list(stages[stages.index(stage):])
        count = len(remaining)
        worker = runtime.timeout_seconds + runtime.worker_cleanup_seconds if runtime else None
        interval = runtime.minimum_spacing_seconds if runtime else None
        first = count*worker + max(0, count-1)*interval if runtime else None
        maximum_calls = count*(1 + runtime.timeout_retry_limit) if runtime else None
        maximum = maximum_calls*worker + max(0, maximum_calls-1)*interval if runtime else None
        reasons = []
        if topology == INTEGRATED:
            reasons.append(INTEGRATED_CONTINUATION_UNAVAILABLE)
        elif stage != 'B2':
            reasons.append(CONTINUATION_UNAVAILABLE)
        elif omission['status'] != 'B2_UNISSUED_TIMEOUT':
            reasons.append(NO_SAVED_REQUEST)
        else:
            reasons.append('SAVED_B2_CONTEXT_REQUIRES_EXISTING_ADMISSION')
        saved = _upstream(base, ticker, stage, stages=stages) if stage != 'B2' else []
        if any(row['status'] != 'BOUND_SAVED_STAGE' for row in saved):
            reasons.append('UPSTREAM_ACCEPTED_STAGE_UNAVAILABLE_OR_UNVERIFIED')
        if runtime is None:
            reasons.append('BASE_EXECUTION_PROFILE_UNBOUND')
        if available is not None and first is not None and available < first:
            reasons.append('INSUFFICIENT_PREPARATION_WINDOW')
        rows[ticker] = dict(earliest_missing_stage=stage, original_status=omission['status'],
            remaining_stages=remaining, dispatch_authorized=False,
            executor='SAVED_B2_ONLY' if stage == 'B2' and omission['status'] == 'B2_UNISSUED_TIMEOUT' else 'UNAVAILABLE',
            reason_codes=reasons, saved_upstream=saved,
            reservation=dict(scope='HYPOTHETICAL_NEW_CONTINUATION_NOT_EXECUTION_AUTHORITY',
                profile=runtime.execution_profile if runtime else None,
                attempt_timeout_seconds=runtime.timeout_seconds if runtime else None,
                cleanup_seconds=runtime.worker_cleanup_seconds if runtime else None, inter_call_seconds=interval,
                initial_calls=count, maximum_calls=maximum_calls,
                initial_seconds=first, maximum_seconds=maximum,
                fits_initial_window=available >= first if available is not None and first is not None else None,
                saved_b2_requires_original_timeout=stage == 'B2'))
    result = dict(contract='preopen-recovery-eligibility-v1', read_only=True, dispatch_authorized=False,
        base_terminal_sha256=digest(base.terminal), collection_end=end.isoformat(),
        evaluated_at=observed.isoformat() if observed is not None else None,
        remaining_collection_seconds=available, reserved_post_collection_finalization_seconds=finalization,
        collection_deadline_extended=False, subjects=rows)
    return dict(result, receipt_sha256=digest(result))
