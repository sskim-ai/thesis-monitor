"""Exact, local evidence for one timeout recovery. No provider-side claims."""
import hashlib
import json
import os
import re
from app.services.unified_snapshot_contract import digest
from app.services.analysis_topology import (TOPOLOGIES, INTEGRATED, BUSINESS, DECISION,
    model_stages, binding_topology, business_stage, decision_stage, is_business, is_decision)

from app.services.model_execution_plan import CORE_SINGLETON_RETRY, CORE_SINGLETON_RETRY_V2

B2_PER_TICKER_ONE_RETRY_V1 = 'B2_PER_TICKER_ONE_RETRY_V1'
ALL_MODEL_STAGE_ONE_RETRY_V1 = 'ALL_MODEL_STAGE_ONE_RETRY_V1'
ALL_MODEL_STAGE_TWO_RETRY_V2 = 'ALL_MODEL_STAGE_TWO_RETRY_V2'
ALL_STAGE_POLICIES = (ALL_MODEL_STAGE_ONE_RETRY_V1, ALL_MODEL_STAGE_TWO_RETRY_V2)
FULL_RETRY_POLICIES = (B2_PER_TICKER_ONE_RETRY_V1, *ALL_STAGE_POLICIES)
B2_US2_DIAGNOSTIC_V1 = 'B2_US2_DIAGNOSTIC_V1'
B2_SR5_DIAGNOSTIC_V1 = 'B2_SR5_DIAGNOSTIC_V1'
B2_SEMANTIC_REJECTED = 'B2_SEMANTIC_REJECTED'
B2_RESPONSE_FORM_FAILURE = 'B2_RESPONSE_FORM_FAILURE'
B2_PROVIDER_SCHEMA_FAILURE = 'B2_PROVIDER_SCHEMA_FAILURE'
B2_FORMAT_OMISSION_BY_CLASSIFICATION = {
    'RESPONSE_FORM_FAILURE': B2_RESPONSE_FORM_FAILURE,
    'PROVIDER_SCHEMA_FAILURE': B2_PROVIDER_SCHEMA_FAILURE,
}
B2_OUTPUT_OMISSION_STATUSES = frozenset({B2_SEMANTIC_REJECTED, *B2_FORMAT_OMISSION_BY_CLASSIFICATION.values()})
CORE_RECOVERY_NOT_ATTEMPTED = frozenset({'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET'})


def b2_rejection_status(proof):
    return B2_FORMAT_OMISSION_BY_CLASSIFICATION[proof['classification']] if 'classification' in proof else B2_SEMANTIC_REJECTED


def all_stage_retry(binding):
    return binding is not None and binding['policy'] in ALL_STAGE_POLICIES


def stage_tail_retry(binding):
    """New canonical plans use the existing budget with subject-local dependencies."""
    return isinstance(binding,dict) and binding.get('policy') in ALL_STAGE_POLICIES and 'slot_dependencies' in binding


def split_core_retry(binding):
    return stage_tail_retry(binding) and binding.get('core_timeout_retry_mode') in (CORE_SINGLETON_RETRY, CORE_SINGLETON_RETRY_V2)


def retry_limit(binding):
    """Outer retries only; each physical wire request still has retries=0."""
    return 2 if binding and binding.get('policy') == ALL_MODEL_STAGE_TWO_RETRY_V2 else 1


def slot_attempt_limit(binding, slot_id):
    if split_core_retry(binding) and is_business(slot_stage(binding, slot_id)):
        return retry_limit(binding) if slot_id in binding['core_recovery_slots'] else 1
    return 1 + retry_limit(binding)


def policy_for_plan(plan):
    from app.services.analysis_execution_policy import is_modern_sol_profile
    return (ALL_MODEL_STAGE_TWO_RETRY_V2 if is_modern_sol_profile(plan.execution_profile)
            else ALL_MODEL_STAGE_ONE_RETRY_V1)


def timeout_seconds_for_binding(binding):
    if binding and 'execution_profile' in binding:
        from app.services.analysis_execution_policy import runtime_policy_for_profile
        policy = runtime_policy_for_profile(binding['execution_profile'])
        if retry_limit(binding) != policy.timeout_retry_limit:
            raise ValueError('model_retry_execution_profile_mismatch')
        return policy.timeout_seconds
    return 300 if binding and binding.get('policy') == ALL_MODEL_STAGE_TWO_RETRY_V2 else 600


def slot_stage(binding, slot_id):
    return business_stage(binding) if slot_id in binding.get('core_recovery_slots', {}) else binding['slot_stages'].get(slot_id)


def dependency_skips(binding, exhausted, core_completed=None, subject_partitions=None):
    if not stage_tail_retry(binding):
        return set()
    dependencies = binding['slot_dependencies']
    failed = set(exhausted)
    from app.services.model_subject_partition import unavailable_subjects as rejected_subjects
    unavailable_subjects = set()
    partition_unavailable = {stage: rejected_subjects(subject_partitions, before_stage=stage)
                             for stage in ('A', 'B', 'B2', DECISION)}
    if split_core_retry(binding):
        failed -= binding['core_recovery_slots'].keys()
        for parent, rows in (core_completed or {}).items():
            if any(row['status'] == 'ACCEPTED' for row in rows.values()):
                failed.discard(parent)
            unavailable_subjects.update(t for t, row in rows.items() if row['status'] != 'ACCEPTED')
    if not failed <= set(dependencies):
        raise ValueError('timeout_slot_outside_plan')
    unavailable = set(failed)
    while True:
        added = {s for s,deps in dependencies.items() if set(deps)&unavailable
            or ((unavailable_subjects or subject_partitions)
                and binding['slot_stages'][s] in ('A', 'B', 'B2', DECISION)
                and set(binding['slot_subjects'][s]) <= (
                    unavailable_subjects | partition_unavailable[binding['slot_stages'][s]]))}
        if added <= unavailable:
            return unavailable-failed
        unavailable.update(added)


def initial_stage_done(binding, stage, used, exhausted, core_completed=None, subject_partitions=None):
    return {s for s,v in binding['slot_stages'].items() if v==stage} <= set(used)|set(exhausted)|dependency_skips(binding,exhausted,core_completed,subject_partitions)


def earlier_stages_done(binding,stage,accepted,exhausted,core_completed=None,subject_partitions=None):
    order = model_stages(binding_topology(binding))
    prior = {s for s,v in binding['slot_stages'].items() if order.index(v)<order.index(stage)}
    return prior <= set(accepted)|set(exhausted)|dependency_skips(binding,exhausted,core_completed,subject_partitions)


def validate_core_recovery_lineage(value, *, parent, subject):
    from app.services.model_execution_plan import _sha

    expected = {'policy_version', 'parent_slot', 'parent_attempt', 'subject', 'subject_attempt_ordinal',
                'parent_prompt_sha256', 'parent_schema_sha256', 'parent_payload_sha256'}
    if value.get('policy_version') == CORE_SINGLETON_RETRY_V2:
        expected.add('max_subject_attempts')
    if (set(value) != expected or value['policy_version'] not in (CORE_SINGLETON_RETRY, CORE_SINGLETON_RETRY_V2)
            or ('max_subject_attempts' in value and value['max_subject_attempts'] != 3)
            or value['parent_slot'] != parent or value['subject'] != subject
            or value['subject_attempt_ordinal'] != 2
            or not re.fullmatch(r'[A-Za-z0-9_.:-]+-[a-f0-9]{32}', value['parent_attempt'])):
        raise ValueError('core_singleton_lineage_invalid')
    for key in ('parent_prompt_sha256', 'parent_schema_sha256', 'parent_payload_sha256'):
        _sha(value[key])
    return value


def core_recovery_lineage(binding, child_id, bound, timeouts):
    slot = binding['core_recovery_slots'][child_id]
    parent = slot['parent_slot']
    proof, = timeouts[parent]
    validate_timeout(proof, execution_profile=binding.get('execution_profile'))
    value = dict(policy_version=binding['core_timeout_retry_mode'], parent_slot=parent, parent_attempt=proof['attempt_id'],
        subject=slot['subject'], subject_attempt_ordinal=2, parent_prompt_sha256=proof['prompt_sha256'],
        parent_schema_sha256=proof['schema_sha256'], parent_payload_sha256=bound[parent]['payload_sha256'])
    if binding['core_timeout_retry_mode'] == CORE_SINGLETON_RETRY_V2:
        value['max_subject_attempts'] = 3
    return validate_core_recovery_lineage(value, parent=parent, subject=slot['subject'])


def authorized_scope(binding, slot_id, accepted, bound, core_completed=None, subject_partitions=None):
    """Return the exact consumer subset and the accepted upstream artifact pins."""
    stage = slot_stage(binding, slot_id)
    child = binding['core_recovery_slots'].get(slot_id)
    planned = [child['subject']] if child else binding['slot_subjects'][slot_id]
    from app.services.model_subject_partition import unavailable_subjects
    excluded = unavailable_subjects(subject_partitions, before_stage=stage) if stage in ('A', 'B', 'B2', DECISION) else set()
    planned = [t for t in planned if t not in excluded]
    upstream = child['dependencies'] if child else binding['slot_dependencies'][slot_id]
    if stage in ('A', DECISION) and upstream[0] not in accepted:
        rows = (core_completed or {})[upstream[0]]
        subjects = [t for t in planned if rows[t]['status'] == 'ACCEPTED']
        owners = {rows[t]['slot_id']: rows[t]['output_sha256'] for t in subjects}
        if any(accepted.get(k) != v for k,v in owners.items()):
            raise ValueError('core_singleton_accepted_output_changed')
        return subjects, owners
    if stage in ('B','B2',DECISION) and upstream[0] in bound:
        completed = bound[upstream[0]]['subjects']
        planned = [t for t in planned if t in completed]
    return list(planned), {k:accepted[k] for k in upstream}


def verify_core_scope(binding, scope, *, accepted, bound, timeouts, core_completed, subject_partitions=None):
    slot_id = scope['slot_id']
    subjects, outputs = authorized_scope(binding, slot_id, accepted, bound, core_completed, subject_partitions)
    child = binding['core_recovery_slots'].get(slot_id)
    if (not scope['subjects'] == subjects or scope['dependency_outputs'] != outputs
            or (not subjects and scope['stage'] != 'MARKET')
            or (scope.get('core_recovery') != core_recovery_lineage(binding, slot_id, bound, timeouts)
                if child else 'core_recovery' in scope)):
        raise ValueError('core_singleton_consumer_scope_or_proof_invalid')


def core_recovery_closure(binding, parent, *, bound, accepted, attempts, timeouts, skipped, subject_partitions=None):
    children = {key: row for key,row in binding['core_recovery_slots'].items() if row['parent_slot'] == parent}
    if (not children or parent in accepted or len(attempts.get(parent, ())) != 1
            or len(timeouts.get(parent, ())) != 1 or not set(skipped) <= children.keys()):
        raise ValueError('core_singleton_parent_not_confirmed')
    resolved = {}
    for child_id, child in children.items():
        subject = child['subject']
        started = attempts.get(child_id, ())
        lineage = core_recovery_lineage(binding, child_id, bound, timeouts)
        if child_id in skipped and skipped[child_id].startswith('RETRY_'):
            reason = skipped[child_id][6:]
            if (retry_limit(binding) != 2 or reason not in CORE_RECOVERY_NOT_ATTEMPTED
                    or len(started) != 1 or len(timeouts.get(child_id, ())) != 1
                    or child_id in accepted or bound[child_id].get('core_recovery') != lineage):
                raise ValueError('core_singleton_retry_skip_unproven')
            row = dict(status=business_stage(binding)+'_UNISSUED_TIMEOUT', attempts=2,
                       request_sha256=bound[child_id]['payload_sha256'], retry_not_attempted=reason)
        elif child_id in skipped:
            if skipped[child_id] not in CORE_RECOVERY_NOT_ATTEMPTED or started:
                raise ValueError('core_singleton_invalid_skip')
            row = dict(status=skipped[child_id], attempts=1, request_sha256=bound[parent]['payload_sha256'])
        elif not 1 <= len(started) <= slot_attempt_limit(binding, child_id) or bound[child_id].get('core_recovery') != lineage:
            raise ValueError('core_singleton_unresolved_child')
        elif child_id in (subject_partitions or {}):
            from app.services.model_subject_partition import validate_subject_partition
            proof = subject_partitions[child_id]
            validate_subject_partition(proof, started[-1], payload_sha256=bound[child_id]['payload_sha256'],
                                       subjects=[subject], stage=business_stage(binding))
            failure = proof['rejected'][subject]
            suffix = ('SEMANTIC_REJECTED' if failure['classification'] == 'SEMANTIC_REJECT'
                      else failure['classification'])
            row = dict(status=business_stage(binding) + '_' + suffix, attempts=proof['attempts'],
                request_sha256=proof['request_sha256'], response_sha256=proof['response_sha256'],
                classification=failure['classification'], output_errors=failure['errors'],
                partition_sha256=digest(proof))
        elif child_id in accepted and len(timeouts.get(child_id, ())) == len(started) - 1:
            row = dict(status='ACCEPTED', attempts=1 + len(started), output_sha256=accepted[child_id],
                       request_sha256=bound[child_id]['payload_sha256'])
        elif len(timeouts.get(child_id, ())) == len(started) == slot_attempt_limit(binding, child_id) and child_id not in accepted:
            row = dict(status=business_stage(binding)+'_UNISSUED_TIMEOUT', attempts=1 + len(started), request_sha256=bound[child_id]['payload_sha256'])
        else:
            raise ValueError('core_singleton_unresolved_child')
        resolved[subject] = dict(row, slot_id=child_id)
    return resolved


def timeout_omissions(plan, exhausted, bound, attempts, *, core_completed=None, deferred_not_attempted=None, not_attempted=None):
    """A failed batch is the root; never report a dependent uncalled slot as a timeout."""
    deferred_not_attempted, not_attempted = deferred_not_attempted or {}, not_attempted or {}
    if ((deferred_not_attempted.keys() | not_attempted.keys()) - set(exhausted)
            or deferred_not_attempted.keys() & not_attempted.keys()):
        raise ValueError('model_deadline_omission_scope')
    from app.services.model_subject_partition import OMISSION_STATUSES
    result = {ticker:row for rows in (core_completed or {}).values() for ticker,row in rows.items()
              if row['status'] != 'ACCEPTED' and row['status'] not in OMISSION_STATUSES}
    if not set(exhausted) <= {s.slot_id for s in plan.all_slots}:
        raise ValueError('timeout_slot_outside_plan')
    for slot in plan.slots:
        if slot.slot_id not in exhausted or slot.slot_id in (core_completed or {}):
            continue
        count = len(attempts.get(slot.slot_id, ()))
        limit = 1 + retry_limit({'policy': policy_for_plan(plan)})
        not_called = not_attempted.get(slot.slot_id)
        paused = deferred_not_attempted.get(slot.slot_id)
        if (slot.stage not in ('CORE','A','B','B2', BUSINESS, DECISION)
                or (not_called and (count != 0 or not_called not in CORE_RECOVERY_NOT_ATTEMPTED))
                or (paused and (not 1 <= count < limit or paused not in CORE_RECOVERY_NOT_ATTEMPTED))
                or (not not_called and not paused and count != limit)):
            raise ValueError('stage_tail_timeout_exhaustion_scope')
        scope = bound[slot.slot_id]
        subjects = tuple(scope['subjects'])
        if (scope['stage']!=slot.stage or subjects != (tuple(t for t in slot.subjects if t in subjects)
                if plan.core_timeout_retry_mode and slot.stage in ('A','B',DECISION) else slot.subjects)):
            raise ValueError('stage_tail_timeout_scope_drift')
        for ticker in subjects:
            if ticker in result:
                raise ValueError('duplicate_timeout_root_subject')
            result[ticker] = dict(status=slot.stage + ('_' + not_called if not_called else '_UNISSUED_TIMEOUT'),
                slot_id=slot.slot_id, request_sha256=scope['payload_sha256'], attempts=count,
                **({'retry_not_attempted': paused} if paused else {}))
    return result


def semantic_omissions(plan, semantic_rejected, bound, attempts):
    from app.services.model_invocation_journal import validate_semantic_rejection

    return _b2_rejection_omissions(plan, semantic_rejected, bound, attempts, validate_semantic_rejection)


def b2_output_omissions(plan, semantic_rejected, format_rejected, bound, attempts):
    from app.services.model_invocation_journal import validate_format_rejection

    semantic = semantic_omissions(plan, semantic_rejected, bound, attempts)
    invalid = _b2_rejection_omissions(plan, format_rejected, bound, attempts, validate_format_rejection)
    if semantic.keys() & invalid.keys():
        raise ValueError('b2_output_rejection_overlap')
    return {**semantic, **invalid}


def _b2_rejection_omissions(plan, rejected, bound, attempts, validate):
    """Translate only journaled single-subject B2 rejections into output omissions."""
    if not rejected:
        return {}
    planned = {slot.slot_id: slot for slot in plan.slots}
    if not set(rejected) <= set(planned):
        raise ValueError('semantic_reject_slot_outside_plan')
    result = {}
    for slot_id, proof in rejected.items():
        slot = planned[slot_id]
        scope = bound.get(slot_id, {})
        active = attempts.get(slot_id, ())
        if (not is_decision(slot.stage) or len(slot.subjects) != 1
                or scope.get('slot_id') != slot.slot_id or scope.get('stage') != slot.stage
                or tuple(scope.get('subjects', ())) != slot.subjects or not 1 <= len(active) <= 1 + retry_limit({'policy': policy_for_plan(plan)})):
            raise ValueError('b2_semantic_omission_scope_drift')
        ticker = slot.subjects[0]
        if ticker in result or active[-1].get('ordinal') != len(active):
            raise ValueError('b2_semantic_omission_binding_drift')
        validate(proof, active[-1], payload_sha256=scope['payload_sha256'])
        result[ticker] = dict(status=b2_rejection_status(proof), slot_id=slot_id, **proof)
    return result


def verify_tail_coverage(b2, plan, *, exhausted, bound, attempts, semantic_rejected=None, format_rejected=None,
                         core_completed=None, deferred_not_attempted=None, not_attempted=None, subject_partitions=None):
    expected = timeout_omissions(plan,exhausted,bound,attempts,core_completed=core_completed,
        deferred_not_attempted=deferred_not_attempted, not_attempted=not_attempted)
    rejected = b2_output_omissions(plan, semantic_rejected or {}, format_rejected or {}, bound, attempts)
    if set(expected) & set(rejected):
        raise ValueError('stage_tail_conflicting_omission_causes')
    expected.update(rejected)
    from app.services.model_subject_partition import partition_omissions
    partitioned = partition_omissions(plan, subject_partitions, bound, attempts)
    if expected.keys() & partitioned.keys():
        raise ValueError('stage_tail_conflicting_partition_causes')
    expected.update(partitioned)
    ordinary = {s.subjects[0] for s in plan.slots if is_decision(s.stage)}
    if b2.get('unissued',{})!=expected or set(b2['rows'])!=ordinary-set(expected):
        raise ValueError('stage_tail_final_coverage_drift')
    return expected


def stock_slot_retry(binding, slot_id):
    if split_core_retry(binding) and is_business(slot_stage(binding, slot_id)):
        return slot_id in binding['core_recovery_slots'] and retry_limit(binding) == 2
    return bool(binding and (slot_id in binding['b2_slots'] or all_stage_retry(binding)
        and binding['slot_stages'].get(slot_id) in ('CORE', 'A', 'B', 'B2', BUSINESS, DECISION)))


def roster_model_ceiling(subjects, *, core_timeout_retry_mode=None, retry_policy=ALL_MODEL_STAGE_ONE_RETRY_V1,
                         topology='CANONICAL_PRODUCTION', execution_profile=None):
    """Pre-Source upper bound; actual frozen slots can only reduce this."""
    policy = retry_policy
    n = len(subjects)
    if n < 1:
        raise ValueError('scheduled_monitoring_empty_roster')
    batch_size = 3
    if execution_profile is not None:
        from app.services.analysis_execution_policy import runtime_policy_for_profile
        runtime = runtime_policy_for_profile(execution_profile)
        if runtime.timeout_retry_limit != retry_limit({'policy': policy}):
            raise ValueError('model_retry_execution_profile_mismatch')
        batch_size = runtime.business_batch_size
    batches = (n + batch_size - 1) // batch_size
    if core_timeout_retry_mode not in (None, CORE_SINGLETON_RETRY, CORE_SINGLETON_RETRY_V2):
        raise ValueError('core_singleton_retry_mode_invalid')
    if policy not in ALL_STAGE_POLICIES:
        raise ValueError('model_retry_policy_invalid')
    retries = retry_limit({'policy': policy})
    if (core_timeout_retry_mode == CORE_SINGLETON_RETRY_V2) != (policy == ALL_MODEL_STAGE_TWO_RETRY_V2 and core_timeout_retry_mode is not None):
        raise ValueError('core_retry_policy_version_mismatch')
    model_stages(topology)  # Reject unknown topology before authorizing a budget.
    return (1 + retries) * (1 + (batches if topology == INTEGRATED else 3 * batches) + n) + (retries * (n-batches) if core_timeout_retry_mode else 0)


def retry_policy_limits(policy, *, plan=None):
    if policy in FULL_RETRY_POLICIES:
        if plan is not None:
            plan.validate()
            if (plan.topology not in TOPOLOGIES
                    or len(plan.cohort.market_subjects) != 1
                    or next(iter(plan.cohort.market_subjects)) not in ('kr','us')
                    or sum(s.stage=='MARKET' for s in plan.slots)!=1
                    or any(len(s.subjects)!=1 or len(s.security_ids)!=1 for s in plan.slots if is_decision(s.stage))):
                raise ValueError('model_b2_retry_single_market_plan_required')
            base = len(plan.slots)
            reserves = retry_limit({'policy': policy}) * base if policy in ALL_STAGE_POLICIES else sum(s.stage=='B2' for s in plan.slots)
            if plan.core_timeout_retry_mode:
                if policy not in ALL_STAGE_POLICIES:
                    raise ValueError('core_singleton_requires_existing_all_stage_budget')
                reserves += retry_limit({'policy': policy}) * (len(plan.core_recovery_slots) - sum(is_business(s.stage) for s in plan.slots))
            return base,reserves,base+reserves
        if policy in ALL_STAGE_POLICIES:
            # No fixed population or call count exists for this policy.
            return 0,0,0
        # Legacy callers without a frozen plan retain the original US contract.
        return 29,13,42
    if policy == B2_US2_DIAGNOSTIC_V1:
        return 6,2,8
    if policy == B2_SR5_DIAGNOSTIC_V1:
        return 11,4,15
    raise ValueError('model_b2_retry_policy_unknown')


def b2_retry_binding(plan, policy=B2_PER_TICKER_ONE_RETRY_V1):
    plan.validate()
    if policy in ALL_STAGE_POLICIES and policy != policy_for_plan(plan):
        raise ValueError('model_retry_execution_profile_mismatch')
    if (plan.topology not in TOPOLOGIES or len(plan.cohort.market_subjects)!=1
            or (policy not in FULL_RETRY_POLICIES and list(plan.cohort.market_subjects)!=['us'])):
        raise ValueError('model_b2_retry_original_us_plan_required')
    if policy == B2_US2_DIAGNOSTIC_V1 and tuple(plan.cohort.market_subjects['us']) != ('GOOGL','MU'):
        raise ValueError('model_b2_retry_exact_diagnostic_subjects_required')
    if policy == B2_SR5_DIAGNOSTIC_V1 and (
            tuple(plan.cohort.market_subjects['us']) != ('CRCL','HUT','SKHY','TSM','WULF')
            or tuple(plan.cohort.limitation_subjects) != ('SKHY',)):
        raise ValueError('model_b2_retry_exact_sr5_limitation_scope_required')
    base,_,maximum=retry_policy_limits(policy,plan=plan)
    value = dict(policy=policy, plan_sha256=plan.sha256,
        base_slots=base, maximum=maximum,
        slot_stages={s.slot_id:s.stage for s in plan.slots},
        b2_slots={s.slot_id:s.subjects[0] for s in plan.slots if is_decision(s.stage) and len(s.subjects) == 1})
    from app.services.vnext_execution_profile import SOL_62_HIGH_V1
    if plan.execution_profile == SOL_62_HIGH_V1.contract:
        value['execution_profile'] = plan.execution_profile
    if getattr(plan,'batch_local_dependencies',False):
        if policy not in ALL_STAGE_POLICIES:
            raise ValueError('stage_tail_requires_existing_all_stage_budget')
        value['slot_dependencies'] = {s.slot_id:list(s.dependencies) for s in plan.slots}
    if plan.core_timeout_retry_mode:
        value.update(core_timeout_retry_mode=plan.core_timeout_retry_mode,
            slot_subjects={s.slot_id:list(s.subjects) for s in plan.slots},
            core_recovery_slots={s.slot_id:dict(parent_slot=s.retry_of_slot, subject=s.subjects[0],
                security_id=s.security_ids[0], dependencies=list(s.dependencies)) for s in plan.core_recovery_slots})
    validate_b2_retry_binding(value)
    return value


def validate_b2_retry_binding(value):
    policy=value.get('policy') if isinstance(value,dict) else None
    base,reserves,maximum = retry_policy_limits(policy)
    if policy in FULL_RETRY_POLICIES:
        base = len(value.get('slot_stages',{}))
        reserves = retry_limit({'policy': policy}) * base if policy in ALL_STAGE_POLICIES else len(value.get('b2_slots',{}))
        if split_core_retry(value):
            reserves += retry_limit(value) * (len(value['core_recovery_slots']) - list(value['slot_stages'].values()).count(business_stage(value)))
        maximum = base + reserves
    b2_count = list(value.get('slot_stages',{}).values()).count(decision_stage(value)) if policy in ALL_STAGE_POLICIES else reserves
    required = {'policy','plan_sha256','base_slots','maximum','slot_stages','b2_slots'}
    if 'execution_profile' in value:
        from app.services.vnext_execution_profile import SOL_62_HIGH_V1
        required.add('execution_profile')
        if value['execution_profile'] != SOL_62_HIGH_V1.contract or policy != ALL_MODEL_STAGE_TWO_RETRY_V2:
            raise ValueError('model_retry_execution_profile_mismatch')
    if stage_tail_retry(value):
        required.add('slot_dependencies')
    if split_core_retry(value):
        required.update({'core_timeout_retry_mode','slot_subjects','core_recovery_slots'})
    if (type(value) is not dict or set(value) != required
            or not re.fullmatch('[a-f0-9]{64}', value['plan_sha256'])
            or type(value['base_slots']) is not int or value['base_slots'] != base
            or type(value['maximum']) is not int or value['maximum'] != maximum
            or len(value['slot_stages']) != base or len(value['b2_slots']) != b2_count
            or base<1 or list(value['slot_stages'].values()).count('MARKET')!=1
            or any(stage not in set(model_stages(binding_topology(value))) for stage in value['slot_stages'].values())
            or len(set(value['b2_slots'].values())) != b2_count
            or value['policy'] == B2_US2_DIAGNOSTIC_V1 and set(value['b2_slots'].values()) != {'GOOGL','MU'}
            or value['policy'] == B2_SR5_DIAGNOSTIC_V1 and set(value['b2_slots'].values()) != {'CRCL','HUT','TSM','WULF'}
            or set(value['b2_slots']) != {s for s,stage in value['slot_stages'].items() if is_decision(stage)}
            or any(not s or not t for s,t in value['b2_slots'].items())):
        raise ValueError('model_b2_per_ticker_retry_binding_invalid')
    if stage_tail_retry(value):
        stages = value['slot_stages']
        deps = value['slot_dependencies']
        previous = ({BUSINESS:'MARKET', DECISION:BUSINESS} if binding_topology(value) == INTEGRATED
                    else {'CORE':'MARKET','A':'CORE','B':'A','B2':'B'})
        if (not isinstance(deps,dict) or set(deps)!=set(stages)
                or any(not isinstance(ds,list) or
                    (ds!=[] if stages[s]=='MARKET' else
                     len(ds)!=1 or stages.get(ds[0])!=previous[stages[s]])
                    for s,ds in deps.items())):
            raise ValueError('stage_tail_dependency_binding_invalid')
    if split_core_retry(value):
        if (value['core_timeout_retry_mode'] == CORE_SINGLETON_RETRY_V2) != (policy == ALL_MODEL_STAGE_TWO_RETRY_V2):
            raise ValueError('core_retry_policy_version_mismatch')
        verify_core_binding(value)
    return value


def verify_core_binding(value):
    stages, deps = value['slot_stages'], value['slot_dependencies']
    subjects, children = value['slot_subjects'], value['core_recovery_slots']
    if (set(subjects) != set(stages) or set(children) & set(stages)
            or any(len(ts) != len(set(ts)) or bool(ts) == (stages[s] == 'MARKET') for s,ts in subjects.items())
            or any(set(row) != {'parent_slot','subject','security_id','dependencies'}
                   or not is_business(stages.get(row['parent_slot'])) or not row['security_id']
                   or row['dependencies'] != deps[row['parent_slot']] for row in children.values())):
        raise ValueError('core_singleton_plan_binding_invalid')
    expected = [(s,t) for s,ts in subjects.items() if is_business(stages[s]) for t in ts]
    if sorted(expected) != sorted((row['parent_slot'], row['subject']) for row in children.values()):
        raise ValueError('core_singleton_plan_subject_coverage_invalid')


def market_timeout_retry_cap(binding, *, retry_cap=0, retry_market='us'):
    if binding is not None:
        validate_b2_retry_binding(binding)
        if all_stage_retry(binding):
            if retry_market not in ('kr','us') or type(retry_cap) is not int or retry_cap != 0:
                raise ValueError('model_all_stage_retry_scope_invalid')
            return retry_limit(binding)
        if (retry_market not in ('kr','us') or type(retry_cap) is not int or retry_cap not in (0,1)
                or retry_cap and binding['policy']!=B2_PER_TICKER_ONE_RETRY_V1):
            raise ValueError('model_combined_retry_scope_invalid')
        # Explicit cap1 reserves MARKET independently; legacy US cap0 stays unchanged.
        return int(binding['policy']==B2_PER_TICKER_ONE_RETRY_V1 and (retry_cap==1 or retry_market=='us'))
    if retry_market == 'kr':
        if binding is not None or type(retry_cap) is not int or retry_cap != 1:
            raise ValueError('model_kr_market_retry_scope_invalid')
        return 1
    if retry_market != 'us':
        raise ValueError('model_market_retry_market_invalid')
    return 0


def b2_retry_budget_bounds(binding, *, retry_cap=0, retry_market='us'):
    """US retries share the approved remainder after every initial call is reserved."""
    market_timeout_retry_cap(binding, retry_cap=retry_cap, retry_market=retry_market)
    maximum = binding['maximum'] + retry_cap
    if all_stage_retry(binding):
        return maximum, maximum
    minimum = (binding['base_slots']
        if retry_market == 'us' and retry_cap == 0 and binding['policy'] == B2_PER_TICKER_ONE_RETRY_V1
        else maximum)
    return minimum, maximum


def confirmed_timeout(path, *, worker_pid, worker_returncode, receipt, prompt_sha256, schema_sha256,
                      frozen_market=None, timeout_seconds=600, execution_profile=None):
    from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1
    from app.services.analysis_execution_policy import runtime_policy_for_profile
    if timeout_seconds not in (300, 600):
        raise ValueError('model_timeout_duration_invalid')
    runtime = runtime_policy_for_profile(execution_profile if execution_profile is not None
                                        else SOL_HIGH_V2 if timeout_seconds == 300 else SOL_HIGH_V1)
    if runtime.timeout_seconds != timeout_seconds:
        raise ValueError('model_timeout_execution_profile_mismatch')
    profile = runtime.profile
    if (worker_returncode != 0 or receipt.get('status') != 'FAIL'
            or receipt.get('error_code') != 'TRANSPORT_TIMEOUT' or receipt.get('process_started') is not True
            or receipt.get('cli_returncode') != -9):
        return None
    try:
        os.killpg(worker_pid, 0)
    except ProcessLookupError:
        pass
    except OSError:
        return None
    else:
        return None
    try:
        exit_path, event_path = path/'market-cli-exit.json', path/'events.jsonl'
        dispatch_path = path/'market-cli-dispatch.json'
        raw_path = path/'raw-output.json'
        if raw_path.exists() or raw_path.is_symlink() or any(
                f.is_symlink() or not f.is_file() or f.stat().st_size > 128*1024
                for f in (exit_path,event_path,dispatch_path)):
            return None
        end, dispatch = (json.loads(f.read_bytes()) for f in (exit_path,dispatch_path))
        events = event_path.read_bytes()
        if not events.endswith(b'\n') or [json.loads(line)['type'] for line in events.splitlines()] != [
                'thread.started','turn.started']:
            return None
        from app.services.production_model_profile import DEFAULT_SOL_INPUT_BYTES, sol_prompt_limit_bytes
        from app.services.unified_run_artifacts import sha256_bytes
        inputs = path/'approved-input'
        caps = ((inputs/'prompt.txt', sol_prompt_limit_bytes(frozen_market)),
                (inputs/'provider-wire-schema.json', DEFAULT_SOL_INPUT_BYTES))
        if (any(f.is_symlink() or not f.is_file() or f.stat().st_size > cap for f,cap in caps)
                or sha256_bytes((inputs/'prompt.txt').read_bytes()) != prompt_sha256
                or sha256_bytes((inputs/'provider-wire-schema.json').read_bytes()) != schema_sha256
                or dispatch['timeout_seconds'] != timeout_seconds or dispatch['sandbox'] != 'read-only'
                or dispatch['model'] != profile.model or dispatch['effort'] != profile.effort
                or end['timed_out'] is not True or end['process_started'] is not True
                or end['event_scan_truncated'] is not False or end['completed_turns'] != 0
                or end['first_event'] != 'thread.started' or end['last_event'] != 'turn.started'
                or end['cli_returncode'] != -9 or not timeout_seconds <= end['elapsed_seconds'] <= timeout_seconds + runtime.worker_cleanup_seconds):
            return None
        proof = dict(attempt_id=path.name, prompt_sha256=prompt_sha256, schema_sha256=schema_sha256,
            event_sha256=hashlib.sha256(events).hexdigest(), elapsed_seconds=end['elapsed_seconds'],
            started_at=dispatch['dispatched_at'], ended_at=end['ended_at'], worker_group_reaped=True,
            remote_completion_and_billing='UNOBSERVED', error='TRANSPORT_TIMEOUT')
        if timeout_seconds == 300:
            proof.update(policy_version=ALL_MODEL_STAGE_TWO_RETRY_V2, timeout_seconds=300)
        if profile == SOL_62_HIGH_V1:
            proof.update(execution_profile=profile.contract, model=profile.model, effort=profile.effort)
        validate_timeout(proof, execution_profile=profile)
        return proof
    except (OSError, ValueError, TypeError, KeyError):
        return None


def validate_timeout(proof, *, expected_timeout_seconds=None, execution_profile=None):
    from datetime import datetime
    from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1
    from app.services.analysis_execution_policy import runtime_policy_for_profile

    fields = {'attempt_id','prompt_sha256','schema_sha256','event_sha256','elapsed_seconds',
              'started_at','ended_at','worker_group_reaped','remote_completion_and_billing','error'}
    seconds = 600
    if 'policy_version' in proof or 'timeout_seconds' in proof:
        fields.update({'policy_version', 'timeout_seconds'})
        if proof.get('policy_version') != ALL_MODEL_STAGE_TWO_RETRY_V2 or proof.get('timeout_seconds') != 300:
            raise ValueError('model_retry_timeout_policy_invalid')
        seconds = 300
    profile = SOL_HIGH_V2 if seconds == 300 else SOL_HIGH_V1
    if 'execution_profile' in proof or 'model' in proof or 'effort' in proof:
        fields.update({'execution_profile', 'model', 'effort'})
        if (proof.get('execution_profile') != SOL_62_HIGH_V1.contract
                or proof.get('model') != SOL_62_HIGH_V1.model or proof.get('effort') != SOL_62_HIGH_V1.effort
                or seconds != SOL_62_HIGH_V1.timeout_seconds):
            raise ValueError('model_retry_timeout_execution_profile_invalid')
        profile = SOL_62_HIGH_V1
    runtime = runtime_policy_for_profile(profile)
    if execution_profile is not None and runtime_policy_for_profile(execution_profile).profile != profile:
        raise ValueError('model_retry_timeout_execution_profile_mismatch')
    if expected_timeout_seconds is not None and seconds != expected_timeout_seconds:
        raise ValueError('model_retry_timeout_policy_mismatch')
    if (set(proof) != fields
            or not re.fullmatch(r'[A-Za-z0-9_.:-]+-[a-f0-9]{32}', proof['attempt_id'])
            or any(not re.fullmatch('[a-f0-9]{64}', proof[k]) for k in ('prompt_sha256','schema_sha256','event_sha256'))
            or not seconds <= proof['elapsed_seconds'] <= seconds + runtime.worker_cleanup_seconds or proof['worker_group_reaped'] is not True
            or proof['remote_completion_and_billing'] != 'UNOBSERVED' or proof['error'] != 'TRANSPORT_TIMEOUT'):
        raise ValueError('model_retry_timeout_proof_invalid')
    started, ended = (datetime.fromisoformat(proof[k]) for k in ('started_at','ended_at'))
    if started.utcoffset() is None or ended.utcoffset() is None or started >= ended:
        raise ValueError('model_retry_timeout_clock_invalid')


def verify_b2_coverage(output, *, subjects, slots, exhausted, bound, attempts):
    omissions = output.get('unissued',{})
    rows = output['rows']
    scope = {s.subjects[0]:s.slot_id for s in slots if is_decision(s.stage)}
    if (set(scope) != set(subjects) or set(rows)&set(omissions) or set(rows)|set(omissions) != set(subjects)
            or set(exhausted) != {scope[t] for t in omissions}):
        raise ValueError('production_partial_b2_original_coverage_gap')
    for t, value in omissions.items():
        slot = scope[t]
        expected = dict(status='B2_UNISSUED_TIMEOUT', slot_id=slot,
            request_sha256=bound[slot]['payload_sha256'], attempts=len(attempts[slot]))
        if value != expected:
            raise ValueError('production_partial_b2_original_timeout_gap')


def verify_render_partition(*, messages, subjects, slots, b2, journal, accepted_content_sha256, plan=None,
                            include_summary=False, summary_presentation_version=None):
    from app.services.unified_snapshot_contract import digest

    omitted = b2.get('unissued',{})
    ordinary = subjects
    if plan is not None:
        from app.services.model_execution_plan import ModelExecutionPlan

        if type(plan) is not ModelExecutionPlan:
            raise ValueError('research_timeout_original_model_plan_required')
        plan.validate()
        if (len(plan.cohort.market_subjects)!=1 or tuple(slots) != plan.slots
                or tuple(subjects) != next(iter(plan.cohort.market_subjects.values()))):
            raise ValueError('research_timeout_plan_scope_drift')
        limits = set(plan.cohort.limitation_subjects)
        ordinary = tuple(t for t in subjects if t not in limits)
    skipped = set()
    semantic_rejected = journal.get('semantic_rejected', {})
    format_rejected = journal.get('format_rejected', {})
    subject_partitions = journal.get('subject_partitions', {})
    if plan is not None and plan.batch_local_dependencies:
        verify_tail_coverage(b2,plan,exhausted=journal['exhausted'],bound=journal['bound'],attempts=journal['attempts'],
            semantic_rejected=semantic_rejected, format_rejected=format_rejected,
            core_completed=journal.get('core_completed'),
            deferred_not_attempted=journal.get('deferred_not_attempted'), not_attempted=journal.get('not_attempted'),
            subject_partitions=subject_partitions)
        skipped = dependency_skips(b2_retry_binding(plan,policy_for_plan(plan)),journal['exhausted'],
                                   journal.get('core_completed'), subject_partitions)
    else:
        if semantic_rejected or format_rejected or subject_partitions:
            raise ValueError('b2_semantic_omissions_require_stage_tail_plan')
        verify_b2_coverage(b2, subjects=ordinary, slots=slots, exhausted=journal['exhausted'],
            bound=journal['bound'], attempts=journal['attempts'])
    market=next(iter(plan.cohort.market_subjects)) if plan is not None else 'us'
    expected_ids = {'MARKET_'+market.upper(),*subjects}
    if include_summary:
        expected_ids.add('SUMMARY_'+market.upper())
        from app.services.monitoring_summary import telegram_message_parts, verify_summary_message
        verify_summary_message(messages=messages,market=market,subjects=subjects,omitted=omitted,
            expected_cutoff=plan.cohort.cutoff if plan is not None else None,
            expected_generation=plan.cohort.run_id if plan is not None else None,
            expected_presentation=summary_presentation_version)
        if any(m.get('telegram_parts') != telegram_message_parts(m) for m in messages):
            raise ValueError('research_telegram_partition_drift')
    unavailable = journal['exhausted'] | semantic_rejected.keys() | format_rejected.keys()
    never_called = set(journal.get('not_attempted', {}))
    inherited = set(journal['inherited'])
    if inherited:
        from app.services.retained_regular_resume import LINEAGE
        if plan is None or not include_summary or inherited & journal['used']:
            raise ValueError('research_retained_render_scope')
        for slot_id, lineage in journal['inherited'].items():
            scope = journal['bound'].get(slot_id, {})
            if (lineage.get('contract') != LINEAGE or scope.get('stage') not in (('MARKET', 'BUSINESS_CORE') if plan.topology == 'INTEGRATED_ANALYSIS_V1' else ('MARKET', 'CORE'))
                    or lineage.get('new_execution_generation') != plan.cohort.run_id
                    or lineage.get('source_generation') != plan.cohort.source_generation
                    or lineage.get('payload_sha256') != scope.get('payload_sha256')
                    or lineage.get('output_sha256') != journal['accepted'].get(slot_id)
                    or lineage.get('new_model_invocations') != 0
                    or lineage.get('current_validation') != 'PASS'):
                raise ValueError('research_retained_render_lineage')
    required_slots = {s.slot_id for s in slots}
    if plan is not None and plan.core_timeout_retry_mode:
        required_slots.update(s.slot_id for s in plan.core_recovery_slots if s.slot_id in journal['used'])
    if (journal['stopped']
            or set(journal['accepted']) != required_slots-unavailable-skipped
            or set(journal['used'])&skipped
            or journal['used'] != (set(journal['accepted']) | unavailable) - never_called - inherited
            or sorted(m['message_id'] for m in messages) != sorted(expected_ids-set(omitted))
            or digest(messages) != accepted_content_sha256
            or any(m.get('NO_SEND') is not True or not m.get('text') for m in messages)):
        raise ValueError('research_timeout_render_partition_drift')
    for slot in (s for s in slots if is_decision(s.stage) and s.subjects[0] not in omitted):
        row = b2['rows'][slot.subjects[0]]
        result = row['result']
        if slot.stage == DECISION:
            receipt = row.get('render_receipt', {})
            expected = dict(slot_id=slot.slot_id,
                payload_sha256=journal['bound'][slot.slot_id]['payload_sha256'],
                raw_sha256=journal['accepted'][slot.slot_id])
            if (result['status'] != 'PASS' or result['ticker'] != slot.subjects[0]
                    or result.get('integrated_execution') != expected
                    or receipt.get('model_stage') != DECISION
                    or receipt.get('model_dispatch_authority') is not False
                    or receipt.get('separate_b2_model_call') is not False
                    or receipt.get('integrated_slot_id') != expected['slot_id']
                    or receipt.get('integrated_payload_sha256') != expected['payload_sha256']
                    or receipt.get('integrated_raw_sha256') != expected['raw_sha256']
                    or result.get('render_receipt_sha256') != digest(receipt)
                    or result['request_sha256'] != receipt.get('request_sha256')):
                raise ValueError('research_integrated_accepted_decision_drift')
            continue
        if (result['status'] != 'PASS' or result['ticker'] != slot.subjects[0]
                or result['request_sha256'] != journal['bound'][slot.slot_id]['payload_sha256']
                or result['attempts'][-1]['raw_sha256'] != journal['accepted'][slot.slot_id]):
            raise ValueError('research_timeout_accepted_b2_drift')


def read_no_send_partition(cycle, *, plan, invocation_journal, archived=False):
    """Cold integrity readback of validated stage artifacts; no live Owner is issued."""
    if plan.topology == INTEGRATED:
        from app.services.integrated_readback import read_integrated_partition
        return read_integrated_partition(cycle, plan=plan, invocation_journal=invocation_journal)
    from app.services.model_invocation_journal import read_invocation_journal
    from app.services.production_b2_execution import verify_accepted_artifact
    from app.services.research_artifact_budget import plain_path
    from app.services.research_no_send_run import PARTIAL, RESEARCH_STAGES, TERMINAL
    from app.services.research_request_storage import load_stage_request, load_stage_response
    from app.services.unified_snapshot_contract import digest

    plan.validate()
    cycle, invocation_journal = plain_path(cycle), plain_path(invocation_journal)
    terminal = json.loads((cycle/'terminal.json').read_bytes())
    binding = terminal['child_binding']
    if (terminal['status'] not in {PARTIAL,TERMINAL} or terminal['normal_messages_sent'] is not False
            or terminal['failure_notifications_sent'] is not False or binding['plan_sha256'] != plan.sha256
            or binding['run_id'] != plan.cohort.run_id or binding['source_generation'] != plan.cohort.source_generation
            or binding['assessment_date'] != plan.cohort.assessment_date
            or [r['stage'] for r in terminal['stage_receipts']] != list(RESEARCH_STAGES)):
        raise ValueError('research_timeout_cold_terminal_drift')
    outputs = {}
    for row in terminal['stage_receipts']:
        folder = cycle/row['stage'].lower()
        request = load_stage_request(folder/'request.json', expected_logical_sha256=row['logical_request_sha256'],
            expected_storage_sha256=row['storage_record_sha256'])
        response = load_stage_response(folder/'response.json',request)
        if (row['status'] != 'PASS' or request['run_id'] != plan.cohort.run_id
                or request['snapshot']['child_binding'] != binding or request['inputs'] != outputs
                or digest(response) != row['response_sha256']):
            raise ValueError('research_timeout_cold_stage_drift')
        outputs[row['stage']] = response
    b2, messages = outputs['B2']['output'],outputs['RENDER']['output']['messages']
    omitted = b2.get('unissued',{})
    if (bool(omitted) != (terminal['status'] == PARTIAL) or terminal.get('unissued',{}) != omitted
            or terminal['messages'] != messages or terminal['messages_sha256'] != digest(messages)):
        raise ValueError('research_timeout_cold_render_drift')
    raw = invocation_journal.read_bytes()
    if not raw:
        raise ValueError('research_timeout_cold_empty_journal')
    identity = json.loads(raw.split(b'\n',1)[0])['identity']
    cap = identity.get('timeout_retry_cap', 0)
    per_ticker = identity.get('b2_retry_policy')
    market=next(iter(plan.cohort.market_subjects))
    retry_market=identity.get('timeout_retry_market','us')
    if plan.batch_local_dependencies and not stage_tail_retry(per_ticker):
        raise ValueError('research_timeout_cold_stage_tail_binding_missing')
    if per_ticker is not None and (per_ticker != b2_retry_binding(plan,per_ticker['policy'])
            or cap not in (0,1) or cap and per_ticker['policy']!=B2_PER_TICKER_ONE_RETRY_V1
            or retry_market!=market):
        raise ValueError('research_timeout_cold_per_ticker_scope')
    if type(cap) is not int or cap not in (0,1,2) or (not (cap or per_ticker) and omitted):
        raise ValueError('research_timeout_cold_retry_scope')
    maximum = per_ticker['maximum']+cap if per_ticker else len(plan.slots)+cap
    if per_ticker:
        minimum, full_maximum = b2_retry_budget_bounds(per_ticker, retry_cap=cap, retry_market=retry_market)
        maximum = terminal.get('model_acceptances',{}).get('approved_max_invocations',maximum)
        if type(maximum) is not int or not minimum <= maximum <= full_maximum:
            raise ValueError('research_timeout_cold_retry_budget_scope')
    expected = dict(contract='model-invocation-journal-v1',plan_sha256=plan.sha256, maximum=maximum)
    if cap:
        expected['timeout_retry_cap'] = cap
    if per_ticker:
        expected['b2_retry_policy'] = per_ticker
    if retry_market=='kr':
        expected['timeout_retry_market']='kr'
    retained_slots = identity.get('retained_slots', {})
    if retained_slots:
        from app.services.retained_regular_resume import map_retained_bindings
        if (market != 'us' or binding.get('include_summary') is not True
                or map_retained_bindings(plan, list(retained_slots.values())) != retained_slots):
            raise ValueError('research_cold_retained_plan_drift')
        expected['retained_slots'] = retained_slots
    journal = read_invocation_journal(raw, expected)
    if set(journal['inherited']) != set(retained_slots):
        raise ValueError('research_cold_retained_prefix_incomplete')
    verify_render_partition(messages=messages,subjects=plan.cohort.market_subjects[market],slots=plan.slots,b2=b2,
        journal=journal,accepted_content_sha256=outputs['VALIDATE']['output']['content_sha256'],plan=plan,
        include_summary=binding.get('include_summary') is True,
        summary_presentation_version=binding.get('summary_presentation_version'))
    for ticker, row in b2['rows'].items():
        folder = plain_path(cycle/'b2'/ticker)
        result = row['result']
        verify_accepted_artifact(folder, result, row['authorization'], archived=archived)
    for slot_id, lineage in journal['inherited'].items():
        import hashlib
        scope = journal['bound'][slot_id]
        batch = 1 if scope['stage'] == 'MARKET' else scope['batch_id']
        folder = plain_path(cycle/scope['stage'].lower()/f"model-{batch}")
        receipt = json.loads(plain_path(folder/'retained-revalidation.json').read_bytes())
        original_raw = plain_path(folder/'retained-response.raw').read_bytes()
        rows = outputs[scope['stage']]['output']['rows']
        matching = [row for row in rows if row['batch'] == batch]
        if (receipt != dict(status='RETAINED_REVALIDATED', lineage=lineage, lineage_sha256=digest(lineage),
                            raw_sha256=lineage['output_sha256'], new_model_invocations=0)
                or hashlib.sha256(original_raw).hexdigest() != lineage['output_sha256']
                or len(matching) != 1 or matching[0]['output'] != json.loads(original_raw)
                or matching[0]['raw_sha256'] != lineage['output_sha256']
                or matching[0]['payload_sha256'] != scope['payload_sha256']):
            raise ValueError('research_cold_retained_artifact_drift')
    if plan.batch_local_dependencies:
        from app.services.model_subject_partition import OMISSION_STATUSES, verify_partition_files
        for stage in ('CORE','A','B'):
            expected_omissions = {t:r for t,r in omitted.items() if (r['status']==stage+'_UNISSUED_TIMEOUT' or r['status'] in
                                      {stage+'_NOT_ATTEMPTED_DEADLINE', stage+'_NOT_ATTEMPTED_BUDGET'})
                                  or stage == 'CORE' and r['status'] in CORE_RECOVERY_NOT_ATTEMPTED
                                  or r['status'] in OMISSION_STATUSES and r['status'].startswith(stage + '_')}
            if outputs[stage]['output'].get('unissued',{})!=expected_omissions:
                raise ValueError('research_timeout_cold_upstream_omission_drift')
        for slot_id, proof in journal.get('subject_partitions', {}).items():
            scope = journal['bound'][slot_id]
            folder = cycle/proof['stage'].lower()/f"model-{scope['batch_id']}"/f"attempt-{proof['attempts']}"
            verify_partition_files(folder, proof)
            matching = [row for row in outputs[proof['stage']]['output']['rows']
                        if row['batch'] == scope['batch_id']]
            try:
                from app.services.core_business_facets_wire import decode_response
                original_output = decode_response(plain_path(folder/'response.raw').read_bytes(),
                    stage=proof['stage'], output_projection=(matching[0].get('output_projection')
                                                           if len(matching) == 1 else None))
                form_failure = False
            except (ValueError, UnicodeError):
                original_output, form_failure = None, True
            if (len(matching) != 1 or matching[0].get('subject_partition') != proof
                    or matching[0].get('output') != original_output
                    or matching[0].get('raw_sha256') != proof['response_sha256']
                    or matching[0].get('payload_sha256') != proof['request_sha256']
                    or matching[0].get('subjects') != proof['requested_subjects']
                    or matching[0].get('response_form_failure') is not form_failure
                    or matching[0].get('subject_validation_sha256') != proof['validation_receipt_sha256']):
                raise ValueError('research_cold_subject_partition_row_drift')
    for ticker, omission in omitted.items():
        if (plan.batch_local_dependencies and omission['status'] not in {'B2_UNISSUED_TIMEOUT', 'B2_NOT_ATTEMPTED_DEADLINE', 'B2_NOT_ATTEMPTED_BUDGET'}
                and omission['status'] not in B2_OUTPUT_OMISSION_STATUSES):
            continue
        folder = plain_path(cycle/'b2'/ticker)
        if ((folder/'accepted.json').exists() or (folder/'accepted.json').is_symlink()
                or json.loads(plain_path(folder/'unissued.json').read_bytes()) != omission):
            raise ValueError('research_timeout_cold_unissued_artifact_drift')
        if omission['status'] == B2_SEMANTIC_REJECTED:
            from app.services.production_b2_execution import verify_b2_semantic_rejection
            evidence = verify_b2_semantic_rejection(folder, ordinal=omission['attempts'], expected_ticker=ticker,
                                                  archived=archived)
            if evidence != journal['semantic_rejected'][omission['slot_id']]:
                raise ValueError('research_cold_b2_semantic_reject_artifact_drift')
        elif omission['status'] in B2_OUTPUT_OMISSION_STATUSES:
            from app.services.production_b2_execution import verify_b2_output_rejection

            evidence = verify_b2_output_rejection(folder, ordinal=omission['attempts'],
                classification=omission['classification'], expected_ticker=ticker, archived=archived)
            if evidence != journal['format_rejected'][omission['slot_id']]:
                raise ValueError('research_cold_b2_format_reject_artifact_drift')
    result = dict(status=terminal['status'], count=len(messages), expected=len(binding['message_ids']),
        unissued=sorted(omitted), message_sha256={m['message_id']:digest(m) for m in messages},
        physical_attempts=journal['physical_calls'], timeout_retries=journal['retry_used'])
    if journal.get('semantic_rejected'):
        result['semantic_rejected'] = {t: r for t, r in omitted.items() if r['status'] == B2_SEMANTIC_REJECTED}
    if journal.get('format_rejected'):
        result['format_rejected'] = {t: r for t, r in omitted.items()
            if r['status'] in B2_FORMAT_OMISSION_BY_CLASSIFICATION.values()}
    return result
