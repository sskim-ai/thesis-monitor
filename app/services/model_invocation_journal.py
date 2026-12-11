"""Append-only local invocation accounting. An interrupted intent is never retried."""
import fcntl
import json
from app.services.analysis_topology import BUSINESS, DECISION, business_stage, is_business, is_decision
import os
from pathlib import Path
import re

from app.services.unified_snapshot_contract import digest, encoded
from app.services.model_timeout_retry import (
    B2_FORMAT_OMISSION_BY_CLASSIFICATION, validate_timeout, validate_b2_retry_binding,
    market_timeout_retry_cap, b2_retry_budget_bounds, stock_slot_retry,
    stage_tail_retry, dependency_skips, initial_stage_done, earlier_stages_done,
    split_core_retry, slot_stage, verify_core_scope, core_recovery_closure,
    retry_limit, slot_attempt_limit, timeout_seconds_for_binding,
)


def _empty():
    return dict(bound={}, used=set(), accepted={}, inherited={}, stopped=False,
                attempts={}, timeouts={}, exhausted=set(), semantic_rejected={}, format_rejected={},
                retry_used=0, physical_calls=0, core_completed={}, deferred_not_attempted={}, not_attempted={},
                subject_partitions={})


def running_slots(state, policy):
    unresolved = (state['used'] - state['accepted'].keys() - state['exhausted']
                  - state['semantic_rejected'].keys() - state['format_rejected'].keys()
                  - state.get('local_failures', {}).keys())
    if not stage_tail_retry(policy):
        return unresolved
    return {s for s in unresolved if len(state['attempts'].get(s,()))!=len(state['timeouts'].get(s,()))}


def validate_semantic_rejection(evidence, attempt, *, payload_sha256=None):
    hashes = ('request_sha256', 'authorization_sha256', 'response_sha256', 'failure_receipt_sha256',
              'prompt_sha256', 'schema_sha256')
    errors = evidence.get('semantic_errors') if isinstance(evidence, dict) else None
    if (not isinstance(evidence, dict) or set(evidence) != {*hashes, 'semantic_errors', 'attempt_id', 'attempts'}
            or not attempt or type(evidence['attempts']) is not int or evidence['attempts'] not in (1, 2, 3)
            or evidence['attempts'] != attempt['ordinal']
            or any(evidence[k] != attempt[k] for k in ('attempt_id', 'prompt_sha256', 'schema_sha256'))
            or any(not isinstance(evidence[k], str) or not re.fullmatch('[a-f0-9]{64}', evidence[k]) for k in hashes)
            or (payload_sha256 is not None and evidence['request_sha256'] != payload_sha256)
            or not isinstance(errors, list) or not errors
            or any(not isinstance(error, str) or not error for error in errors)):
        raise ValueError('model_journal_semantic_rejection_proof')


def validate_format_rejection(evidence, attempt, *, payload_sha256=None):
    if (not isinstance(evidence, dict) or not isinstance(evidence.get('classification'), str)
            or evidence['classification'] not in B2_FORMAT_OMISSION_BY_CLASSIFICATION
            or 'output_errors' not in evidence or 'semantic_errors' in evidence):
        raise ValueError('model_journal_format_rejection_proof')
    binding = {key: value for key, value in evidence.items() if key not in ('classification', 'output_errors')}
    validate_semantic_rejection(dict(binding, semantic_errors=evidence['output_errors']), attempt,
        payload_sha256=payload_sha256)


def read_invocation_journal(raw, identity=None):
    if not raw or not raw.endswith(b'\n'):
        raise ValueError('model_journal_torn_write_no_replay')
    rows = [json.loads(line) for line in raw.splitlines()]
    identity = identity if identity is not None else rows[0]['identity']
    state = _empty()
    previous = None
    for index, row in enumerate(rows):
        pin = row.pop('sha256')
        if (digest(row) != pin or row['previous'] != previous or row['sequence'] != index
                or row['identity'] != identity or (index == 0) != (row['event'] == 'OPEN')):
            raise ValueError('model_journal_identity_or_chain_drift')
        _apply(state, row['event'], row['value'], identity)
        previous = pin
    return dict(state, _previous=previous, _count=len(rows))


class ModelInvocationJournal:
    def __init__(self, path, *, plan_sha256, maximum, inherited_market_slot=None, retry_cap=0, b2_retry_policy=None,
                 retry_market='us', retained_slots=None, quality_comparison=False):
        self.path = Path(path)
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise ValueError('model_journal_symlink')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.identity = dict(contract='model-invocation-journal-v1', plan_sha256=plan_sha256, maximum=maximum)
        if quality_comparison:
            self.identity['quality_comparison'] = True
        if inherited_market_slot is not None:
            self.identity['inherited_market_slot'] = inherited_market_slot
        if retained_slots is not None:
            if quality_comparison:
                from app.services.quality_comparison_resume import validate_retained_slots
            else:
                from app.services.retained_regular_resume import validate_retained_slots
            validate_retained_slots(retained_slots)
            if inherited_market_slot is not None:
                raise ValueError('retained_resume_legacy_market_inheritance_conflict')
            self.identity['retained_slots'] = retained_slots
        if type(retry_cap) is not int or retry_cap not in (0, 1, 2) or (retry_cap and inherited_market_slot):
            raise ValueError('model_timeout_retry_cap_invalid')
        if retry_cap:
            self.identity['timeout_retry_cap'] = retry_cap
        if retry_market not in ('us','kr') or retry_market=='kr' and (
                retry_cap not in (0,1) or not (retry_cap or b2_retry_policy)
                or inherited_market_slot or not b2_retry_policy and maximum<2):
            raise ValueError('model_kr_market_retry_journal_scope')
        if retry_market=='kr':
            self.identity['timeout_retry_market']='kr'
        if b2_retry_policy is not None:
            validate_b2_retry_binding(b2_retry_policy)
            minimum, full_maximum = b2_retry_budget_bounds(b2_retry_policy,
                retry_cap=retry_cap, retry_market=retry_market)
            if (retry_cap not in (0,1) or inherited_market_slot
                    or type(maximum) is not int or not minimum <= maximum <= full_maximum
                    or b2_retry_policy['plan_sha256'] != plan_sha256):
                raise ValueError('model_b2_retry_journal_scope')
            market_timeout_retry_cap(b2_retry_policy,retry_cap=retry_cap,retry_market=retry_market)
            self.identity['b2_retry_policy'] = b2_retry_policy
        self.transact('OPEN')

    def transact(self, event, **value):
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        with os.fdopen(os.open(self.path, flags, 0o600), 'r+b') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            raw = f.read()
            state = read_invocation_journal(raw, self.identity) if raw else dict(
                _empty(), _previous=None, _count=0)
            previous, count = state.pop('_previous'), state.pop('_count')
            if event != 'OPEN' or not raw:
                _apply(state, event, value, self.identity)
                row = dict(identity=self.identity, sequence=count, previous=previous, event=event, value=value)
                row['sha256'] = digest(row)
                content = encoded(row)+b'\n'
                from app.services.research_artifact_budget import active_budget
                if (budget := active_budget()) is not None:
                    budget.before_write(self.path, len(content), role='result')
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            return state

def _apply(state, event, value, identity):
        if identity.get('timeout_retry_market') is not None and (
                identity['timeout_retry_market']!='kr' or identity.get('timeout_retry_cap',0) not in (0,1)
                or not (identity.get('timeout_retry_cap') or identity.get('b2_retry_policy'))
                or identity.get('inherited_market_slot')):
            raise ValueError('model_kr_market_retry_journal_scope')
        policy = identity.get('b2_retry_policy')
        retained = identity.get('retained_slots', {})
        if retained:
            if identity.get('quality_comparison'):
                from app.services.quality_comparison_resume import validate_retained_slots
            else:
                from app.services.retained_regular_resume import validate_retained_slots
            validate_retained_slots(retained)
        if policy is not None:
            validate_b2_retry_binding(policy)
            cap=identity.get('timeout_retry_cap',0)
            minimum, full_maximum = b2_retry_budget_bounds(policy, retry_cap=cap,
                retry_market=identity.get('timeout_retry_market','us'))
            if (cap not in (0,1) or identity.get('inherited_market_slot')
                    or type(identity['maximum']) is not int or not minimum <= identity['maximum'] <= full_maximum
                    or identity['plan_sha256'] != policy['plan_sha256']):
                raise ValueError('model_b2_retry_journal_identity')
            market_timeout_retry_cap(policy,retry_cap=cap,retry_market=identity.get('timeout_retry_market','us'))
        if event == 'OPEN':
            return
        if event == 'STOP':
            if proof := value.get('local_failure'):
                from app.services.quality_comparison_failure import validate_local_model_failure
                slot = proof['slot_id']
                attempts = state['attempts'].get(slot, ())
                if (identity.get('quality_comparison') is not True or state['stopped']
                        or not attempts or slot not in running_slots(state, policy)):
                    raise ValueError('qc_local_failure_not_pending')
                validate_local_model_failure(proof, state['bound'][slot], attempts[-1])
                state.setdefault('local_failures', {})[slot] = proof
            state['stopped'] = True
            return
        if state['stopped']:
            raise ValueError('model_journal_failed_cycle_no_more_calls')
        slot = value['slot_id']
        cap = identity.get('timeout_retry_cap', 0)
        retry_enabled = bool(cap or policy)
        unresolved = (state['used'] - state['accepted'].keys() - state['exhausted']
                      - state['semantic_rejected'].keys() - state['format_rejected'].keys()
                  - state.get('local_failures', {}).keys())
        tail = stage_tail_retry(policy)
        split_core = split_core_retry(policy)
        child = policy['core_recovery_slots'].get(slot) if split_core else None
        core_completed = state['core_completed']
        partitions = state['subject_partitions']
        initial_used = state['used'] | state['inherited'].keys()
        running = running_slots(state,policy)
        parked = unresolved-running
        if event == 'BIND':
            scope = value['scope']
            if (slot in state['bound'] or slot != scope['slot_id']
                    or identity.get('timeout_retry_market')=='kr' and scope.get('market')!='kr'
                    or policy and (scope['stage'] != slot_stage(policy, slot)
                        or scope.get('market')!=identity.get('timeout_retry_market','us')
                        or scope['stage'] == 'B2' and scope.get('subjects') != [policy['b2_slots'][slot]])
                    or (tail and (slot in dependency_skips(policy,state['exhausted'],core_completed,partitions)
                        or not earlier_stages_done(policy,scope['stage'],state['accepted'],state['exhausted'],core_completed,partitions)
                        or not split_core and set(scope['dependency_outputs'])!=set(policy['slot_dependencies'][slot])))
                    or (child and (child['parent_slot'] not in parked or running
                        or not initial_stage_done(policy,business_stage(policy),initial_used,state['exhausted'],core_completed,partitions)))
                    or any(state['accepted'].get(k) != v for k,v in scope['dependency_outputs'].items())):
                raise ValueError('model_journal_binding_or_dependency_gap')
            if split_core:
                verify_core_scope(policy, scope, accepted=state['accepted'], bound=state['bound'],
                    timeouts=state['timeouts'], core_completed=core_completed, subject_partitions=partitions)
            state['bound'][slot] = scope
        elif event == 'INHERIT_MARKET':
            scope = state['bound'].get(slot, {})
            lineage = value['lineage']
            if (slot != identity.get('inherited_market_slot') or scope.get('stage') != 'MARKET'
                    or state['used'] or state['accepted'] or lineage['payload_sha256'] != scope['payload_sha256']
                    or lineage['source_generation'] != scope['source_generation'] or lineage['new_model_invocations'] != 0):
                raise ValueError('model_journal_market_inheritance_gap')
            state['inherited'][slot] = lineage
            state['accepted'][slot] = lineage['output_sha256']
        elif event == 'RETAINED_ACCEPT':
            if identity.get('quality_comparison'):
                from app.services.quality_comparison_resume import validate_retained_lineage
            else:
                from app.services.retained_regular_resume import validate_retained_lineage
            scope = state['bound'].get(slot, {})
            lineage = value['lineage']
            if slot in state['used'] or slot in state['accepted'] or running or slot not in retained:
                raise ValueError('retained_resume_slot_not_unused')
            validate_retained_lineage(lineage, retained[slot], scope)
            state['inherited'][slot] = lineage
            state['accepted'][slot] = lineage['output_sha256']
        elif event == 'CONSUME':
            used_primary = state['used'] - policy['core_recovery_slots'].keys() if split_core else state['used']
            if (slot not in state['bound'] or slot in state['used'] or slot in retained
                    or slot == identity.get('inherited_market_slot')
                    or running or (tail and any(
                        slot_stage(policy, other)!=slot_stage(policy, slot)
                        or len(state['attempts'][other])!=1 for other in parked))
                    or (child and (child['parent_slot'] not in parked
                        or not initial_stage_done(policy,business_stage(policy),initial_used,state['exhausted'],core_completed,partitions)))
                    or (not child and len(used_primary) >= (policy['base_slots'] if policy else identity['maximum'] - cap))
                    or state['physical_calls'] >= identity['maximum']):
                raise ValueError('model_journal_used_parallel_or_exhausted')
            if retry_enabled:
                _model_attempt(state, slot, value, expected=1)
            state['used'].add(slot)
            state['physical_calls'] += 1
            if child:
                state['retry_used'] += 1
        elif event == 'TIMEOUT_CONFIRMED':
            proof = value['proof']
            validate_timeout(proof, expected_timeout_seconds=timeout_seconds_for_binding(policy),
                             execution_profile=(policy or {}).get('execution_profile'))
            attempt = state['attempts'].get(slot, ())
            existing = state['timeouts'].get(slot, [])
            if (not retry_enabled or running != {slot} or not attempt or len(existing) != len(attempt)-1
                    or any(proof[k] != attempt[-1][k] for k in ('attempt_id','prompt_sha256','schema_sha256'))):
                raise ValueError('model_journal_timeout_binding')
            state['timeouts'][slot] = [*existing, proof]
        elif event == 'RETRY_ATTEMPT':
            stock_retry = stock_slot_retry(policy, slot)
            market_retry = state['bound'][slot]['stage']=='MARKET' and market_timeout_retry_cap(
                policy,retry_cap=cap,retry_market=identity.get('timeout_retry_market','us'))
            if (not retry_enabled or (running or slot not in parked
                    or not initial_stage_done(policy,state['bound'][slot]['stage'],initial_used,state['exhausted'],core_completed,partitions)
                    or any(slot_stage(policy,other)!=slot_stage(policy,slot) for other in parked)
                    if tail else unresolved != {slot}) or not 1 <= len(state['attempts'].get(slot, ())) < (slot_attempt_limit(policy, slot) if policy else 2)
                    or len(state['timeouts'].get(slot, ())) != len(state['attempts'].get(slot, ()))
                    or (tail and retry_limit(policy) == 2 and any(
                        other != slot and slot_stage(policy, other) == slot_stage(policy, slot)
                        and not (split_core and other in policy['slot_stages'] and is_business(slot_stage(policy, other)))
                        and len(state['attempts'][other]) < len(state['attempts'][slot])
                        for other in parked))
                    or (not (stock_retry or market_retry) if policy else state['retry_used'] >= cap)
                    or policy and state['retry_used'] >= identity['maximum']-policy['base_slots']
                    or identity.get('timeout_retry_market')=='kr' and not (market_retry or stock_retry)
                    or state['physical_calls'] >= identity['maximum']):
                raise ValueError('model_journal_retry_unavailable')
            _model_attempt(state, slot, value, expected=len(state['attempts'][slot]) + 1)
            state['retry_used'] += 1
            state['physical_calls'] += 1
        elif event == 'RETRY_EXHAUSTED':
            attempts = state['attempts'].get(slot, ())
            if (not retry_enabled or (running or slot not in parked
                    or state['bound'][slot]['stage'] not in ('CORE','A','B','B2',BUSINESS,DECISION)
                    if tail else unresolved != {slot} or state['bound'][slot]['stage']!='B2'
                    or identity.get('timeout_retry_market')=='kr')
                    or policy and cap
                    or not attempts or len(state['timeouts'].get(slot, ())) != len(attempts)
                    or (len(attempts) != slot_attempt_limit(policy, slot) if policy else len(attempts) == 1 and state['retry_used'] < cap)):
                raise ValueError('model_journal_b2_exhaustion_unproven')
            state['exhausted'].add(slot)
        elif event in ('RETRY_NOT_ATTEMPTED', 'SLOT_NOT_ATTEMPTED'):
            count = len(state['attempts'].get(slot, ()))
            reason = value['reason']
            scope = state['bound'].get(slot, {})
            retry = event == 'RETRY_NOT_ATTEMPTED'
            if (not tail or retry_limit(policy) != 2 or child or running
                    or scope.get('stage') not in ('CORE', 'A', 'B', 'B2', BUSINESS, DECISION)
                    or reason not in ('NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET')
                    or slot in state['exhausted'] or slot in state['accepted']
                    or (retry and (slot not in parked or not 1 <= count < slot_attempt_limit(policy, slot)
                                   or len(state['timeouts'].get(slot, ())) != count))
                    or (not retry and (count or slot in state['used']))):
                raise ValueError('model_journal_not_attempted_unproven')
            state['deferred_not_attempted' if retry else 'not_attempted'][slot] = reason
            state['exhausted'].add(slot)
        elif event == 'CORE_RECOVERY_CLOSED':
            if (not split_core or running or slot in core_completed or slot not in parked
                    or not initial_stage_done(policy,business_stage(policy),initial_used,state['exhausted'],core_completed,partitions)):
                raise ValueError('model_journal_core_recovery_cannot_close')
            resolved = core_recovery_closure(policy,slot,bound=state['bound'],accepted=state['accepted'],
                attempts=state['attempts'],timeouts=state['timeouts'],skipped=value['skipped'],subject_partitions=partitions)
            core_completed[slot] = resolved
            state['exhausted'].add(slot)
            state['exhausted'].update(row['slot_id'] for row in resolved.values()
                                      if row['status'] == business_stage(policy)+'_UNISSUED_TIMEOUT')
        elif event in ('B2_SEMANTIC_REJECTED', 'B2_FORMAT_REJECTED'):
            scope = state['bound'].get(slot, {})
            attempts = state['attempts'].get(slot, ())
            evidence = value['evidence']
            if (not tail or running != {slot} or scope.get('stage') != 'B2'
                    or len(scope.get('subjects', ())) != 1 or not attempts
                    or len(state['timeouts'].get(slot, ())) != len(attempts) - 1):
                raise ValueError('model_journal_semantic_rejection_scope')
            if event == 'B2_SEMANTIC_REJECTED':
                validate_semantic_rejection(evidence, attempts[-1], payload_sha256=scope['payload_sha256'])
                state['semantic_rejected'][slot] = evidence
            else:
                validate_format_rejection(evidence, attempts[-1], payload_sha256=scope['payload_sha256'])
                if evidence['authorization_sha256'] != scope.get('original_authorization_sha256'):
                    raise ValueError('model_journal_format_rejection_authorization')
                state['format_rejected'][slot] = evidence
        elif event == 'SUBJECT_PARTITION':
            from app.services.model_subject_partition import validate_subject_partition
            scope = state['bound'].get(slot, {})
            attempts = state['attempts'].get(slot, ())
            proof = value['proof']
            if (not tail or running != {slot} or scope.get('stage') not in ('CORE', 'A', 'B', BUSINESS, DECISION)
                    or not attempts or slot in state['subject_partitions']
                    or len(state['timeouts'].get(slot, ())) != len(attempts)-1):
                raise ValueError('model_journal_subject_partition_scope')
            validate_subject_partition(proof, attempts[-1], payload_sha256=scope['payload_sha256'],
                subjects=scope['subjects'], stage=scope['stage'])
            if proof['slot_id'] != slot:
                raise ValueError('model_journal_subject_partition_slot')
            state['subject_partitions'][slot] = proof
            state['accepted'][slot] = proof['response_sha256']
        elif event == 'ACCEPT':
            if (slot not in running or retry_enabled and (
                    len(state['timeouts'].get(slot, ())) == len(state['attempts'][slot])
                    or value.get('attempt_id') != state['attempts'][slot][-1]['attempt_id'])):
                raise ValueError('model_journal_acceptance_gap')
            state['accepted'][slot] = value['output_sha256']
        else:
            raise ValueError('model_journal_unknown_event')


def _model_attempt(state, slot, value, *, expected):
    attempt = value['attempt']
    previous = state['attempts'].get(slot, [])
    pins = ('prompt_sha256','schema_sha256')
    if (set(attempt) != {'attempt_id','ordinal',*pins} or attempt['ordinal'] != expected
            or not re.fullmatch(r'[A-Za-z0-9_.:-]+-[a-f0-9]{32}', attempt['attempt_id'])
            or any(not re.fullmatch('[a-f0-9]{64}', attempt[k]) for k in pins)
            or any(attempt['attempt_id'] == old['attempt_id']
                   for rows in state['attempts'].values() for old in rows)
            or previous and any(attempt[k] != previous[0][k] for k in pins)):
        raise ValueError('model_journal_attempt_identity_changed')
    state['attempts'][slot] = [*previous, attempt]


class SavedB2Journal:
    """A durable, exclusive slot per target. A missing outcome never grants another use."""
    def __init__(self, runtime_root, plan):
        from app.services.research_artifact_budget import plain_path
        from app.services.unified_run_artifacts import durable_json
        self.root = plain_path(runtime_root / 'saved-b2-journal' / plan.invocation_run_id)
        self.plan = plan
        value = plan.model_dump(mode='json')
        target = self.root / 'plan.json'
        try:
            durable_json(target, value, exclusive=True)
        except FileExistsError:
            if json.loads(plain_path(target).read_bytes()) != value:
                raise ValueError('saved_b2_frozen_plan_drift')

    def intent_path(self, ticker, ordinal=1):
        key = digest(ticker)
        return self.root / (key + (f'.attempt-{ordinal}' if self.plan.maximum_attempts_per_target == 3 else '') + '.intent.json')

    def _intents(self, ticker):
        return [json.loads(path.read_bytes()) for ordinal in range(1, self.plan.maximum_attempts_per_target + 1)
                if (path := self.intent_path(ticker, ordinal)).exists()]

    def reserve(self, ticker, attempt):
        from app.services.unified_run_artifacts import durable_json
        slot = self.plan.slot(ticker)
        key = digest(ticker)
        with (self.root / 'plan.json').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = self._intents(ticker)
            ordinal = len(previous) + 1
            sequence = 1 + len(list(self.root.glob('*.intent.json')))
            if (ordinal > self.plan.maximum_attempts_per_target
                    or sequence > len(self.plan.targets) * self.plan.maximum_attempts_per_target
                    or (self.root / (key + '.outcome.json')).exists()):
                raise ValueError('saved_b2_budget_exhausted')
            if previous:
                self._verify_timeouts(ticker, previous)
            value = dict(slot_scope=slot, attempt_id=attempt, physical_call=sequence)
            if self.plan.maximum_attempts_per_target == 3:
                value['ordinal'] = ordinal
            durable_json(self.intent_path(ticker, ordinal), value, exclusive=True)
            return sequence

    def _verify_timeouts(self, ticker, intents):
        for ordinal, intent in enumerate(intents, 1):
            proof = json.loads((self.root / (digest(ticker) + f'.attempt-{ordinal}.timeout.json')).read_bytes())
            validate_timeout(proof, expected_timeout_seconds=300, execution_profile=self.plan.execution_profile)
            slot = self.plan.slot(ticker)
            if (proof['attempt_id'] != intent['attempt_id']
                    or proof['prompt_sha256'] != slot['prompt_sha256']
                    or proof['schema_sha256'] != slot['schema_sha256']):
                raise ValueError('saved_b2_prior_timeout_binding')

    def confirm_timeout(self, ticker, proof):
        from app.services.unified_run_artifacts import durable_json
        if self.plan.maximum_attempts_per_target != 3:
            raise ValueError('saved_b2_legacy_retry_forbidden')
        with (self.root / 'plan.json').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            intents = self._intents(ticker)
            if not intents or (self.root / (digest(ticker) + '.outcome.json')).exists():
                raise ValueError('saved_b2_timeout_without_active_intent')
            validate_timeout(proof, expected_timeout_seconds=300, execution_profile=self.plan.execution_profile)
            slot = self.plan.slot(ticker)
            if (proof['attempt_id'] != intents[-1]['attempt_id']
                    or proof['prompt_sha256'] != slot['prompt_sha256']
                    or proof['schema_sha256'] != slot['schema_sha256']):
                raise ValueError('saved_b2_timeout_binding')
            durable_json(self.root / (digest(ticker) + f'.attempt-{len(intents)}.timeout.json'), proof, exclusive=True)
            return len(intents) < self.plan.maximum_attempts_per_target

    def finish(self, ticker, status, *, result_sha256=None):
        from app.services.unified_run_artifacts import durable_json
        if status not in {'ACCEPTED','FAILED','OUTCOME_UNKNOWN'}:
            raise ValueError('saved_b2_journal_status')
        key = digest(ticker)
        intents = self._intents(ticker)
        if not intents:
            raise ValueError('saved_b2_outcome_without_intent')
        value = dict(status=status, intent_sha256=digest(intents[-1]), result_sha256=result_sha256)
        if self.plan.maximum_attempts_per_target == 3:
            value['physical_attempts'] = len(intents)
        durable_json(self.root / (key + '.outcome.json'), value, exclusive=True)
