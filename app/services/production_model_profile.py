"""Opt-in model policy and finite call accounting, not source or Stage authority."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal
import re

from pydantic import Field, model_validator, model_serializer
from app.services.unified_snapshot_contract import ContractModel, digest

from app.services.vnext_execution_profile import (
    SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, SOL_HIGH_PROFILES, require_profile,
)
from app.services.analysis_execution_policy import is_modern_sol_profile

CONTRACT_V2 = 'official-codex-production-transport-v2-sol-high'
CONTRACT_V3 = 'official-codex-production-transport-v3-sol-high'
CONTRACT_V4 = 'official-codex-production-transport-v4-sol-high'
DEFAULT_SOL_INPUT_BYTES = 384 * 1024


def sol_prompt_limit_bytes(frozen_market):
    """Only plan-bound US and KR prompts have the larger wire allowance."""
    return 640 * 1024 if frozen_market in ('kr', 'us') else DEFAULT_SOL_INPUT_BYTES


def sol_high(profile):
    if require_profile(profile) not in SOL_HIGH_PROFILES:
        raise ValueError('exact_sol_high_profile_required')
    return profile


@dataclass(frozen=True)
class SolHighWirePolicy:
    contract: str = CONTRACT_V2
    profile: str = SOL_HIGH_V1.contract
    model: str = SOL_HIGH_V1.model
    effort: str = SOL_HIGH_V1.effort
    timeout_seconds: int = 600
    max_calls: int = 1
    retries: int = 0
    purpose: str = 'NO_SEND_RESEARCH'

    def validate(self):
        if self not in tuple(SolHighWirePolicy.for_profile(p) for p in SOL_HIGH_PROFILES) or any(type(v) is not int for v in
                (self.timeout_seconds, self.max_calls, self.retries)):
            raise ValueError('sol_high_wire_policy_drift')

    @classmethod
    def for_profile(cls, profile):
        profile = sol_high(profile)
        return cls(contract=(CONTRACT_V4 if profile == SOL_62_HIGH_V1 else
                             CONTRACT_V3 if profile == SOL_HIGH_V2 else CONTRACT_V2),
                   profile=profile.contract, model=profile.model, effort=profile.effort,
                   timeout_seconds=profile.timeout_seconds)


@dataclass(frozen=True)
class ModelCallSlot:
    panel: str
    stage: str
    payload_sha256: str
    kind: str


class FourPanelSolHighCallBudgetV1:
    """Frozen C22Y four-panel experiment, not the generic runtime budget."""
    def __init__(self, slots):
        self.slots = tuple(slots)
        if not 1 <= len(self.slots) <= 6 or len(set(self.slots)) != len(self.slots):
            raise ValueError('sol_high_six_context_plan_required')
        panels = {}
        for slot in self.slots:
            if (type(slot) is not ModelCallSlot or not slot.panel
                    or not re.fullmatch('[a-f0-9]{64}', slot.payload_sha256)
                    or slot.kind not in ('market', 'stock')
                    or slot.stage not in ('MARKET', 'CORE', 'A', 'B', 'B2', 'BLIND', 'ADJUDICATION')
                    or (slot.kind == 'market') != (slot.stage == 'MARKET')):
                raise ValueError('sol_high_slot_invalid')
            panels.setdefault(slot.panel, []).append(slot)
        if (sum(rows[0].kind == 'market' for rows in panels.values()) > 2
                or sum(rows[0].kind == 'stock' for rows in panels.values()) > 2):
            raise ValueError('sol_high_four_panel_limit')
        for rows in panels.values():
            if (len({r.kind for r in rows}) != 1 or len({r.stage for r in rows}) != len(rows)
                    or len(rows) > (1 if rows[0].kind == 'market' else 2)):
                raise ValueError('sol_high_panel_context_limit')
        self.used = set()

    def consume(self, panel, stage, payload_sha256):
        matches = [s for s in self.slots if (s.panel, s.stage, s.payload_sha256) ==
                   (panel, stage, payload_sha256)]
        if len(matches) != 1 or matches[0] in self.used or len(self.used) >= 6:
            raise ValueError('sol_high_call_budget_exhausted_or_unplanned')
        self.used.add(matches[0])
        return len(self.used)


from app.services.analysis_topology import TOPOLOGIES, BUSINESS, DECISION, is_business, is_decision


class SolHighCallBudget(FourPanelSolHighCallBudgetV1):
    """Explicit plan cap, shared across markets. The old experiment stays separate."""
    def __init__(self, slots=None, *, plan=None, approved_max_invocations=None, approved_plan_sha256=None,
                 journal_path=None, run_ledger=None, market_origin=None, timeout_retry_cap=0, b2_retry_policy=None,
                 retained_origin=None):
        self.plan = plan
        self.journal = None
        self.market_origin = market_origin
        self.retained_origin = retained_origin
        self.retained_slots = {}
        self.subject_partitions = {}
        self.inherited, self.inherited_market_slot = {}, None
        self.run_ledger, self.run_intents = run_ledger, {}
        self.timeout_retry_cap = timeout_retry_cap
        self.retry_market = run_ledger.identity.get('timeout_retry_market','us') if run_ledger is not None else 'us'
        kr_market_retry = self.retry_market=='kr'
        if kr_market_retry and timeout_retry_cap and (plan is None or approved_max_invocations is None or approved_max_invocations<len(plan.slots)+1):
            raise ValueError('KR_MARKET_RETRY_BUDGET_APPROVAL_REQUIRED')
        self.b2_retry_policy = None
        if b2_retry_policy is not None:
            from app.services.model_timeout_retry import b2_retry_binding, b2_retry_budget_bounds, all_stage_retry
            if plan is None:
                raise ValueError('model_per_ticker_retry_original_plan_required')
            binding = b2_retry_binding(plan,b2_retry_policy)
            minimum, maximum = b2_retry_budget_bounds(binding, retry_cap=timeout_retry_cap,
                retry_market=self.retry_market)
            if (timeout_retry_cap not in (0,1)
                    or journal_path is None or run_ledger is None or market_origin is not None
                    or run_ledger.identity.get('b2_retry_policy') != b2_retry_policy
                    or type(approved_max_invocations) is not int
                    or not minimum <= approved_max_invocations <= maximum
                    or (run_ledger.identity['max_models'] < approved_max_invocations if all_stage_retry(binding)
                        else run_ledger.identity['max_models'] != approved_max_invocations)):
                raise ValueError('model_per_ticker_retry_requires_new_campaign_cap:'+str(maximum))
            self.b2_retry_policy = binding
            from app.services.model_timeout_retry import market_timeout_retry_cap
            market_timeout_retry_cap(self.b2_retry_policy,retry_cap=timeout_retry_cap,retry_market=self.retry_market)
            if list(plan.cohort.market_subjects)!=[self.retry_market]:
                raise ValueError('model_retry_market_identity_mismatch')
        elif run_ledger is not None and run_ledger.identity.get('b2_retry_policy'):
            raise ValueError('model_b2_retry_ledger_policy_mismatch')
        self.retry_enabled = bool(timeout_retry_cap or self.b2_retry_policy)
        from app.services.model_timeout_retry import all_stage_retry
        self.retry_capacity = (approved_max_invocations-self.b2_retry_policy['base_slots']
            if all_stage_retry(self.b2_retry_policy) else
            min(len(self.b2_retry_policy['b2_slots']),
                approved_max_invocations-self.b2_retry_policy['base_slots'])
            if self.b2_retry_policy else timeout_retry_cap)
        self.exhausted, self.timeouts, self.attempts, self.core_completed = set(), {}, {}, {}
        self.semantic_rejected, self.format_rejected = {}, {}
        self.deferred_not_attempted, self.not_attempted = {}, {}
        self.physical_calls = self.retry_used = 0
        self.active_attempts = {}
        if run_ledger is not None and run_ledger.identity.get('timeout_retry_cap',0) != timeout_retry_cap:
            raise ValueError('model_timeout_retry_ledger_cap_mismatch')
        if (type(timeout_retry_cap) is not int or timeout_retry_cap not in (0,1,2)
                or timeout_retry_cap and (plan is None or journal_path is None or run_ledger is None
                    or market_origin is not None or run_ledger.identity.get('timeout_retry_cap') != timeout_retry_cap
                    or run_ledger.identity.get('max_models') != approved_max_invocations
                    or plan.topology not in TOPOLOGIES
                    or list(plan.cohort.market_subjects) != [self.retry_market]
                    or kr_market_retry and timeout_retry_cap!=1
                    or not self.b2_retry_policy and approved_max_invocations != len(plan.slots)+timeout_retry_cap)):
            raise ValueError('model_timeout_retry_requires_approved_new_us_campaign')
        if plan is None:
            if approved_max_invocations is not None or approved_plan_sha256 is not None or journal_path is not None or run_ledger is not None or market_origin is not None:
                raise ValueError('dynamic_model_plan_required')
            super().__init__(slots)
            self.maximum = len(self.slots)
            return
        from app.services.model_execution_plan import ModelExecutionPlan
        if slots is not None or type(plan) is not ModelExecutionPlan:
            raise ValueError('exact_model_execution_plan_required')
        plan.validate()
        if market_origin is not None:
            from app.services.accepted_market_replay import AcceptedMarketOrigin
            markets = [s for s in plan.slots if s.stage == 'MARKET']
            if type(market_origin) is not AcceptedMarketOrigin or journal_path is None or len(markets) != 1 or markets[0].market != 'kr':
                raise ValueError('model_market_inheritance_requires_single_kr_plan_and_journal')
            self.inherited_market_slot = markets[0].slot_id
        if (type(approved_max_invocations) is not int or approved_max_invocations < len(plan.slots)-bool(market_origin)
                or approved_max_invocations < 0 or approved_plan_sha256 != plan.sha256):
            raise ValueError('model_plan_not_within_approved_cap_or_hash')
        self.approved_plan_sha256 = approved_plan_sha256
        self.maximum = approved_max_invocations
        self.slots = plan.slots
        self.used, self.bound, self.accepted = set(), {}, {}
        self.stopped = False
        if retained_origin is not None:
            if run_ledger is not None and run_ledger.identity.get('quality_resume'):
                from app.services.quality_comparison_resume import retained_slot_bindings
            else:
                from app.services.retained_regular_resume import retained_slot_bindings
            if market_origin is not None or run_ledger is None or journal_path is None:
                raise ValueError('retained_resume_live_model_ledger_required')
            self.retained_slots = retained_slot_bindings(retained_origin, plan, run_ledger)
        if journal_path is not None:
            from app.services.model_invocation_journal import ModelInvocationJournal
            self.journal = ModelInvocationJournal(journal_path, plan_sha256=plan.sha256, maximum=self.maximum,
                inherited_market_slot=self.inherited_market_slot, retry_cap=timeout_retry_cap,
                b2_retry_policy=self.b2_retry_policy,retry_market=self.retry_market,
                retained_slots=self.retained_slots or None,
                quality_comparison=bool(run_ledger is not None and run_ledger.identity.get('quality_source')
                                        and plan.topology == 'INTEGRATED_ANALYSIS_V1'))
            self._journal_state('OPEN')
            if self.retry_enabled and self.physical_calls:
                raise ValueError('model_timeout_campaign_restart_not_allowed')

    def _journal_state(self, event, **value):
        if self.journal is not None:
            state = self.journal.transact(event, **value)
            self.used, self.bound, self.accepted, self.inherited, self.stopped = (
                state[k] for k in ('used', 'bound', 'accepted', 'inherited', 'stopped'))
            self.exhausted, self.timeouts, self.attempts, self.physical_calls, self.retry_used = (
                state[k] for k in ('exhausted','timeouts','attempts','physical_calls','retry_used'))
            self.semantic_rejected, self.format_rejected = state['semantic_rejected'], state['format_rejected']
            self.core_completed = state.get('core_completed', {})
            self.deferred_not_attempted = state.get('deferred_not_attempted', {})
            self.not_attempted = state.get('not_attempted', {})
            self.subject_partitions = state.get('subject_partitions', {})
            self.local_failures = state.get('local_failures', {})

    @property
    def split_core(self):
        from app.services.model_timeout_retry import split_core_retry

        return split_core_retry(self.b2_retry_policy)

    def stop(self, *, global_stop=True):
        self.stopped = True
        self._journal_state('STOP')
        if self.run_ledger is not None:
            if global_stop:
                self.run_ledger.stop('MODEL_STAGE_FAILED')
            else:
                pending=self.run_ledger.state()['pending']
                if pending is not None:
                    if pending not in self.run_intents.values():
                        raise ValueError('model_local_rejection_wrong_intent')
                    self.run_ledger.reject_model_output(pending)
                elif self.plan is not None:
                    market=next(iter(self.plan.cohort.market_subjects))
                    if market not in self.run_ledger.state()['failed_markets']:
                        self.run_ledger.market_failed(market,'CANONICAL_OUTPUT_VALIDATION_REJECTED')

    def _verify_plan(self):
        self._journal_state('OPEN')
        if self.stopped:
            raise ValueError('model_failed_cycle_no_more_calls')
        if self.plan.sha256 != self.approved_plan_sha256:
            raise ValueError('model_plan_changed_after_approval')
        self.plan.validate()

    def request_slot(self, stage, request):
        batch = request['batch']
        if stage == 'MARKET':
            if batch != 1:
                raise ValueError('model_market_batch_invalid')
            batch = None
        subjects = tuple(request['subjects'])
        candidates = self.plan.all_slots if self.split_core else self.slots
        matches = [s for s in candidates if (s.market, s.stage, s.batch_id) == (request['market'], stage, batch)
                   and (s.subjects == subjects or self.split_core and stage in ('A', 'B', DECISION)
                        and subjects and tuple(t for t in s.subjects if t in subjects) == subjects)]
        if len(matches) != 1:
            raise ValueError('model_request_scope_outside_frozen_plan')
        return matches[0]

    def bind_stage(self, stage, request):
        """One payload binding after original upstream acceptances, never at compile time."""
        self._verify_plan()
        slot = self.request_slot(stage, request)
        if (slot.slot_id in self.bound
                or request['source_generation_id'] != self.plan.cohort.source_generation
                or request['execution_generation_id'] != self.plan.cohort.run_id
                or digest(request['payload']) != request['payload_sha256']):
            raise ValueError('model_payload_binding_or_upstream_acceptance_gap')
        subjects = list(slot.subjects)
        if self.split_core:
            from app.services.model_timeout_retry import authorized_scope

            subjects, dependencies = authorized_scope(self.b2_retry_policy, slot.slot_id,
                self.accepted, self.bound, self.core_completed, self.subject_partitions)
            if subjects != list(request['subjects']):
                raise ValueError('model_core_recovery_consumer_subset_drift')
        else:
            if set(slot.dependencies) - self.accepted.keys():
                raise ValueError('model_payload_binding_or_upstream_acceptance_gap')
            dependencies = {key: self.accepted[key] for key in slot.dependencies}
        scope = dict(plan_sha256=self.plan.sha256, cohort_sha256=self.plan.cohort.sha256,
            slot_id=slot.slot_id, market=slot.market, stage=slot.stage, batch_id=slot.batch_id,
            subjects=subjects, security_ids=[identity for ticker,identity in zip(slot.subjects, slot.security_ids, strict=True)
                                            if ticker in subjects],
            source_generation=slot.source_generation, execution_profile=slot.execution_profile,
            payload_sha256=request['payload_sha256'], build_receipt_sha256=digest(request),
            dependency_outputs=dependencies)
        if slot.retry_of_slot is not None:
            from app.services.model_timeout_retry import core_recovery_lineage

            scope['core_recovery'] = core_recovery_lineage(self.b2_retry_policy, slot.slot_id, self.bound, self.timeouts)
        if stage == 'B2' and self.plan.batch_local_dependencies and 'original_authorization_sha256' in request:
            from app.services.model_execution_plan import _sha
            scope['original_authorization_sha256'] = _sha(request['original_authorization_sha256'])
        if self.journal is not None:
            self._journal_state('BIND', slot_id=slot.slot_id, scope=scope)
        else:
            self.bound[slot.slot_id] = scope
        return dict(scope, dependency_outputs=dict(scope['dependency_outputs']))

    def consume(self, panel, stage, payload_sha256, *, slot_scope=None, attempt=None):
        if self.plan is None:
            if slot_scope is not None:
                raise ValueError('dynamic_slot_on_legacy_four_panel_budget')
            return super().consume(panel, stage, payload_sha256)
        self._verify_plan()
        # B2's original transport signature supplies the exact ticker. Its slot
        # must already have been bound from the canonical B2 request by the Bridge.
        if slot_scope is None and stage == 'B2':
            rows = [s for s in self.bound.values() if s['stage'] == 'B2' and s['subjects'] == [panel]
                    and s['payload_sha256'] == payload_sha256]
            slot_scope = rows[0] if len(rows) == 1 else None
        if not isinstance(slot_scope, dict):
            raise ValueError('frozen_model_slot_scope_required')
        slot_id = slot_scope.get('slot_id')
        retry = attempt is not None and attempt['ordinal'] > 1
        if (self.bound.get(slot_id) != slot_scope or slot_scope['stage'] != stage or slot_id in self.retained_slots
                or (self.inherited_market_slot is not None and (
                    slot_id == self.inherited_market_slot or self.inherited_market_slot not in self.inherited))
                or slot_scope['payload_sha256'] != payload_sha256
                or self.retry_enabled != (attempt is not None)
                or self.retry_enabled and retry and slot_id not in self.active_attempts
                or (slot_id in self.used) != retry
                or max(len(self.used),self.physical_calls) >= self.maximum):
            raise ValueError('model_slot_scope_drift_used_or_budget_exhausted')
        if self.run_ledger is not None:
            kwargs = dict(attempt=attempt) if attempt is not None else {}
            self.run_intents[slot_id] = self.run_ledger.before_model(self.plan, slot_scope, **kwargs)
        try:
            if self.journal is not None:
                kwargs = dict(attempt=attempt) if attempt is not None else {}
                self._journal_state('RETRY_ATTEMPT' if retry else 'CONSUME', slot_id=slot_id, **kwargs)
            else:
                self.used.add(slot_id)
        except Exception:
            if self.run_ledger is not None:
                self.run_ledger.stop('MODEL_INTENT_NOT_DISPATCHED')
            raise
        if attempt is not None:
            self.active_attempts[slot_id] = attempt
            return self.physical_calls
        return len(self.used)

    def confirmed_timeout(self, slot_id, proof):
        self._verify_plan()
        if not self.retry_enabled or self.active_attempts.get(slot_id) != self.attempts[slot_id][-1]:
            raise ValueError('model_timeout_recovery_not_in_active_process')
        self._journal_state('TIMEOUT_CONFIRMED', slot_id=slot_id, proof=proof)
        try:
            self.run_ledger.model_confirmed_timeout(self.run_intents[slot_id], proof)
        except Exception:
            self.stop()
            raise
        if self.run_ledger.identity.get('quality_first_attempt_cap') is not None:
            # The real timeout receipt is already recorded; do not enter the
            # regular retry or singleton recovery path for a bounded comparison.
            self.stop()
            raise ValueError('quality_comparison_confirmed_timeout_no_retry')
        if self.split_core and is_business(self.bound[slot_id]['stage']):
            # The recovered subject consumes its own single physical invocation.
            # Exhaustion and the parent completion record are closed together afterwards.
            from app.services.model_timeout_retry import slot_attempt_limit
            return (self.plan.slot(slot_id).retry_of_slot is None
                    or len(self.attempts[slot_id]) < slot_attempt_limit(self.b2_retry_policy, slot_id))
        fresh = self.run_ledger.identity.get('fresh_timeout_retry_market')
        from app.services.model_timeout_retry import market_timeout_retry_cap, stock_slot_retry, slot_attempt_limit
        stock_retry = stock_slot_retry(self.b2_retry_policy, slot_id)
        market_retry = self.bound[slot_id]['stage']=='MARKET' and market_timeout_retry_cap(
            self.b2_retry_policy,retry_cap=self.timeout_retry_cap,retry_market=self.retry_market)
        maximum_attempts = slot_attempt_limit(self.b2_retry_policy, slot_id) if self.b2_retry_policy else 2
        if (self.physical_calls < self.maximum and len(self.attempts[slot_id]) < maximum_attempts
                and (not self.b2_retry_policy or self.retry_used < self.maximum-self.b2_retry_policy['base_slots'])
                and (stock_retry or market_retry
                    if self.b2_retry_policy else self.retry_used < self.timeout_retry_cap)
                and (self.retry_market!='kr' or market_retry or stock_retry)
                and (not fresh or self.bound[slot_id]['stage'] == 'B2' or market_retry or stock_retry)):
            return True
        from app.services.model_timeout_retry import stage_tail_retry
        tail = stage_tail_retry(self.b2_retry_policy)
        if ((tail and self.bound[slot_id]['stage'] in ('CORE','A','B','B2', BUSINESS, DECISION)
                and len(self.attempts[slot_id])==maximum_attempts)
                or (self.bound[slot_id]['stage'] == 'B2' and self.retry_market!='kr'
                and not (self.b2_retry_policy and self.timeout_retry_cap)
                and (not self.b2_retry_policy or len(self.attempts[slot_id]) == maximum_attempts))):
            self._journal_state('RETRY_EXHAUSTED', slot_id=slot_id)
            try:
                if tail:
                    self.run_ledger.model_slot_timeout_exhausted(self.bound[slot_id])
                else:
                    self.run_ledger.model_b2_timeout_exhausted(self.bound[slot_id])
            except Exception:
                self.stop()
                raise
        return False

    def can_consume_core_recovery(self):
        from app.services.model_timeout_retry import dependency_skips

        self._verify_plan()
        skipped = dependency_skips(self.b2_retry_policy, self.exhausted, self.core_completed, self.subject_partitions)
        required = {s.slot_id for s in self.slots} - self.used - self.inherited.keys() - skipped
        return self.maximum - self.physical_calls > len(required)

    def close_deferred_retry(self, slot_id, reason):
        """Record a real timeout followed by a retry that was never dispatched."""
        self._verify_plan()
        self._journal_state('RETRY_NOT_ATTEMPTED', slot_id=slot_id, reason=reason)
        try:
            self.run_ledger.model_retry_not_attempted(self.bound[slot_id], reason)
        except Exception:
            self.stop()
            raise

    def close_unstarted_slot(self, slot_id, reason):
        """Close a bound slot before I/O without manufacturing an attempt."""
        self._verify_plan()
        self._journal_state('SLOT_NOT_ATTEMPTED', slot_id=slot_id, reason=reason)
        try:
            self.run_ledger.model_slot_not_attempted(self.bound[slot_id], reason)
        except Exception:
            self.stop()
            raise

    def close_core_recovery(self, parent_slot, skipped):
        self._verify_plan()
        if not self.split_core or self.journal is None or self.run_ledger is None:
            raise ValueError('frozen_core_recovery_budget_required')
        self._journal_state('CORE_RECOVERY_CLOSED', slot_id=parent_slot, skipped=skipped)
        try:
            self.run_ledger.model_core_recovery_closed(self.bound[parent_slot]['market'], parent_slot, skipped)
        except Exception:
            self.stop()
            raise
        return deepcopy(self.core_completed[parent_slot])

    def inherit_market(self, *, session, item, snapshot):
        from app.services.accepted_market_replay import verify_market_replay

        self._verify_plan()
        if self.market_origin is None or self.used or self.accepted or self.bound:
            raise ValueError('model_market_inheritance_not_new_cycle')
        session.verify_model_build('MARKET', item)
        row, lineage = verify_market_replay(self.market_origin, snapshot=snapshot, session=session, item=item)
        session.accept('MARKET', item, row['output'])
        scope = self.bind_stage('MARKET', item)
        self._journal_state('INHERIT_MARKET', slot_id=scope['slot_id'], lineage=lineage)
        if self.run_ledger is not None:
            self.run_ledger.inherit_market(self.plan, scope, lineage)
        return row

    def resolve_scope(self, panel, stage, payload_sha256, slot_scope=None):
        if slot_scope is None and stage == 'B2':
            rows = [s for s in self.bound.values() if s['stage'] == stage and s['subjects'] == [panel]
                    and s['payload_sha256'] == payload_sha256]
            return rows[0] if len(rows) == 1 else None
        return slot_scope

    def record_acceptance(self, slot_id, *, payload_sha256, output_sha256):
        from app.services.model_execution_plan import _sha
        self._verify_plan()
        if (slot_id not in self.used or slot_id in self.accepted
                or self.bound[slot_id]['payload_sha256'] != payload_sha256):
            raise ValueError('model_slot_original_acceptance_binding_gap')
        output_sha256 = _sha(output_sha256)
        if self.journal is not None:
            extra = dict(attempt_id=self.active_attempts[slot_id]['attempt_id']) if self.retry_enabled else {}
            self._journal_state('ACCEPT', slot_id=slot_id, output_sha256=output_sha256, **extra)
        else:
            self.accepted[slot_id] = output_sha256
        if self.run_ledger is not None:
            self.run_ledger.result(self.run_intents[slot_id], ok=True,
                **({'model_output_sha256': output_sha256} if self.split_core else {}))

    def record_subject_partition(self, slot_id, proof):
        """Settle one physical batch; preserve its rejected subjects explicitly."""
        self._verify_plan()
        if (self.journal is None or self.run_ledger is None or slot_id not in self.active_attempts
                or slot_id not in self.run_intents or self.active_attempts[slot_id] != self.attempts[slot_id][-1]):
            raise ValueError('model_subject_partition_not_in_active_process')
        self._journal_state('SUBJECT_PARTITION', slot_id=slot_id, proof=proof)
        try:
            self.run_ledger.model_subject_partition(self.run_intents[slot_id], proof)
        except Exception:
            self.stop()
            raise

    def replay_retained(self, *, session, stage, request, directory=None):
        """Revalidate pinned historical bytes without consuming a model attempt."""
        if self.retained_origin is None:
            return None
        self._verify_plan()
        slot = self.request_slot(stage, request)
        if slot.slot_id not in self.retained_slots:
            if set(self.retained_slots) - self.inherited.keys():
                raise ValueError('retained_resume_prefix_not_revalidated')
            return None
        if self.run_ledger is not None and self.run_ledger.identity.get('quality_resume'):
            from app.services.quality_comparison_resume import replay_retained_response
        else:
            from app.services.retained_regular_resume import replay_retained_response
        result, lineage = replay_retained_response(self.retained_origin, session=session, stage=stage,
            request=request, scope=self.bound[slot.slot_id], binding=self.retained_slots[slot.slot_id],
            directory=directory)
        self._journal_state('RETAINED_ACCEPT', slot_id=slot.slot_id, lineage=lineage)
        try:
            self.run_ledger.inherit_retained(self.plan, self.bound[slot.slot_id], lineage)
        except Exception:
            self.stop()
            raise
        return result

    def record_local_qc_failure(self, slot_id, proof):
        """Settle the QC's local failed dispatch, preserving physical usage."""
        self._verify_plan()
        if (self.journal is None or self.run_ledger is None
                or not self.run_ledger.identity.get('quality_source')
                or slot_id not in self.run_intents or slot_id not in self.active_attempts):
            raise ValueError('qc_local_failure_requires_active_attempt')
        key = self.run_intents[slot_id]
        campaign = self.run_ledger.state()
        if campaign['pending'] != key or (campaign.get('runtime') or {}).get('pending'):
            raise ValueError('qc_local_failure_campaign_pending_drift')
        self._journal_state('STOP', local_failure=proof)
        self.run_ledger.result(key, ok=False, model_failure=proof)

    def record_semantic_rejection(self, slot_id, evidence):
        self.record_b2_rejection(slot_id, evidence, format_failure=False)

    def record_b2_rejection(self, slot_id, evidence, *, format_failure):
        from app.services.model_timeout_retry import stage_tail_retry

        self._verify_plan()
        if (not stage_tail_retry(self.b2_retry_policy) or self.journal is None or self.run_ledger is None
                or slot_id not in self.active_attempts or slot_id not in self.run_intents
                or self.active_attempts[slot_id] != self.attempts[slot_id][-1]):
            raise ValueError('model_b2_semantic_rejection_not_in_active_process')
        event = 'B2_FORMAT_REJECTED' if format_failure else 'B2_SEMANTIC_REJECTED'
        self._journal_state(event, slot_id=slot_id, evidence=evidence)
        try:
            if format_failure:
                self.run_ledger.model_b2_format_rejected(self.run_intents[slot_id], evidence)
            else:
                self.run_ledger.model_b2_semantic_rejected(self.run_intents[slot_id], evidence)
        except Exception:
            self.stop()
            raise

    def state(self):
        self._journal_state('OPEN')
        initial_used = self.used - (self.b2_retry_policy or {}).get('core_recovery_slots', {}).keys()
        result = dict(approved_max_invocations=self.maximum, planned_slots=len(self.slots),
                      consumed=len(self.used), remaining=self.maximum-len(self.used),
                      inherited=len(self.inherited), remaining_planned_slots=len(self.slots)-len(initial_used)-len(self.inherited),
                      plan_sha256=self.plan.sha256 if self.plan is not None else None)
        if self.retry_enabled:
            result.update(physical_attempts=self.physical_calls, remaining=self.maximum-self.physical_calls,
                          timeout_retries=self.retry_used,
                          unissued=len(self.exhausted) + len(self.semantic_rejected) + len(self.format_rejected))
        if getattr(self, 'local_failures', {}):
            result['local_failures'] = self.local_failures
        if self.semantic_rejected:
            result['semantic_rejected'] = self.semantic_rejected
        if self.format_rejected:
            result['format_rejected'] = self.format_rejected
        if self.subject_partitions:
            result['subject_partitions'] = self.subject_partitions
        if self.b2_retry_policy:
            result['b2_retry_policy'] = self.b2_retry_policy
            from app.services.model_timeout_retry import stage_tail_retry, dependency_skips
            if stage_tail_retry(self.b2_retry_policy):
                skipped = dependency_skips(self.b2_retry_policy,self.exhausted,self.core_completed,self.subject_partitions)
                result['dependency_skipped_slots'] = sorted(skipped)
                result['remaining_planned_slots'] -= len(skipped)
                result['remaining_planned_slots'] -= len(self.not_attempted)
                if self.split_core:
                    from app.services.model_timeout_retry import timeout_omissions

                    omitted = timeout_omissions(self.plan, self.exhausted, self.bound, self.attempts,
                        core_completed=self.core_completed, deferred_not_attempted=self.deferred_not_attempted,
                        not_attempted=self.not_attempted)
                    result.update(core_recovery_planned=len(self.plan.core_recovery_slots),
                        core_recovery_attempted=len(self.used)-len(initial_used),
                        core_completed=self.core_completed,
                        deferred_not_attempted=self.deferred_not_attempted,
                        not_attempted=self.not_attempted,
                        unissued=len(omitted)+len(self.semantic_rejected)+len(self.format_rejected))
        return result


# A saved request has no active regular DAG or live Source owner. Its slot binds
# the already verified B2 authorization and the two exact model-visible files.

class SavedB2Target(ContractModel):
    ticker: str = Field(pattern=r'^[A-Za-z0-9._-]{1,40}$')
    security_id: str = Field(min_length=1)
    payload_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    authorization_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    prompt_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    schema_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class SavedB2InvocationPlan(ContractModel):
    contract: Literal['preopen-saved-b2-plan-v1', 'preopen-saved-b2-plan-v2', 'preopen-saved-b2-plan-v3'] = 'preopen-saved-b2-plan-v1'
    execution_profile: Literal['SOL_61_HIGH_EXECUTION_V1', 'SOL_61_HIGH_EXECUTION_V2', 'SOL_62_HIGH_EXECUTION_V1'] = SOL_HIGH_V1.contract
    market: Literal['kr', 'us']
    opening_session: date
    invocation_run_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$')
    base_generation_id: str = Field(min_length=1)
    source_generation_id: str = Field(min_length=1)
    base_terminal_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    binding_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    qualification_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    executable_path_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    collection_end: datetime
    targets: tuple[SavedB2Target, ...] = Field(min_length=1)

    @model_validator(mode='after')
    def unique_opening_slots(self):
        if (len({x.ticker for x in self.targets}) != len(self.targets)
                or len({x.security_id for x in self.targets}) != len(self.targets)
                or self.collection_end.utcoffset() is None or self.invocation_run_id == self.base_generation_id):
            raise ValueError('saved_b2_plan_scope_invalid')
        expected = ('preopen-saved-b2-plan-v3' if self.execution_profile == SOL_62_HIGH_V1.contract else
                    'preopen-saved-b2-plan-v2' if self.execution_profile == SOL_HIGH_V2.contract else
                    'preopen-saved-b2-plan-v1')
        if self.contract != expected:
            raise ValueError('saved_b2_plan_execution_policy_mismatch')
        return self

    @model_serializer(mode='wrap')
    def original_wire_unless_configured(self, handler):
        value = handler(self)
        if self.execution_profile == SOL_HIGH_V1.contract:
            value.pop('execution_profile', None)
        return value

    @property
    def maximum_attempts_per_target(self):
        return 3 if is_modern_sol_profile(self.execution_profile) else 1

    @property
    def sha256(self):
        return digest(self.model_dump(mode='json'))

    def slot(self, ticker):
        for target in self.targets:
            if target.ticker == ticker:
                return dict(stage='B2', market=self.market, subjects=[ticker],
                    opening_session=self.opening_session.isoformat(), plan_sha256=self.sha256,
                    **target.model_dump(mode='json'))
        raise ValueError('saved_b2_target_unplanned')


class SavedB2CallBudget:
    """Opening-scoped execution mode, with no retry or inherited regular slots."""
    plan = None
    retry_enabled = False

    def __init__(self, saved_plan, runtime_root):
        from app.services.model_invocation_journal import SavedB2Journal
        self.saved_plan = saved_plan
        self.maximum = len(saved_plan.targets) * saved_plan.maximum_attempts_per_target
        self.journal = SavedB2Journal(Path(runtime_root), saved_plan)

    def consume(self, panel, stage, payload_sha256, *, slot_scope, attempt):
        if (stage != 'B2' or slot_scope != self.saved_plan.slot(panel)
                or slot_scope['payload_sha256'] != payload_sha256):
            raise ValueError('saved_b2_request_drift')
        return self.journal.reserve(panel, attempt)
