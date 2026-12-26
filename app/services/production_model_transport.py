"""Separate production authorization over the qualified official byte executor."""
import asyncio
from copy import deepcopy
from dataclasses import asdict, dataclass
import errno
import json
import math
import os
from pathlib import Path
from datetime import datetime, timezone
from time import monotonic
import signal
import sys
import uuid

from app.services.official_codex_shadow_transport_service import OfficialCodexBinding
from app.services.codex_runtime_binding import CurrentOfficialCodexBinding, validate_binding, binding_from_json
from app.services.official_transport_input_preflight import PREFLIGHT_REJECT_EXIT
from app.services.production_b2_execution import ModelTransportError
from app.services.fixture_context_authority import reject_test_only_production
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded
from app.services.production_model_profile import (
    CONTRACT_V2, DEFAULT_SOL_INPUT_BYTES, SolHighWirePolicy, SolHighCallBudget, SavedB2CallBudget, SavedB2InvocationPlan, SavedB2Target, sol_high, sol_prompt_limit_bytes,
)
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, profile_from_contract
from app.services.analysis_execution_policy import runtime_policy_for_profile, is_modern_sol_profile

CONTRACT = "official-codex-production-transport-v1"
CONTRACT_V3 = 'official-codex-production-transport-v3-dynamic-sol-high'
SAVED_B2_CONTRACT = 'official-codex-production-transport-saved-b2-v1'
ROOT = Path(__file__).resolve().parents[2]
WORKER_GROUP_CLEANUP_SECONDS = 1.0
WORKER_GROUP_UNCONFIRMED = 'WORKER_GROUP_CLEANUP_UNCONFIRMED'


class CoreRecoveryDeadlineBeforeDispatch(RuntimeError):
    """The worker was never started and no physical attempt was consumed."""


class ModelDeadlineBeforeDispatch(CoreRecoveryDeadlineBeforeDispatch):
    """A protected deadline left no complete model/cleanup/finalization window."""


@dataclass(frozen=True)
class ProductionWirePolicy:
    timeout_seconds: int = 600
    max_calls: int = 1
    retries: int = 0
    purpose: str = "PRODUCTION_MONITORING"

    def validate(self):
        if (self.timeout_seconds, self.max_calls, self.retries, self.purpose) != (600, 1, 0, "PRODUCTION_MONITORING"):
            raise ValueError("production_wire_policy_drift")


@dataclass(frozen=True)
class ProductionWireRequest:
    binding: OfficialCodexBinding
    request_id: str
    prompt_sha256: str
    schema_sha256: str
    execution_policy: ProductionWirePolicy | SolHighWirePolicy = ProductionWirePolicy()
    model_plan_scope: dict | None = None
    observe_timeout: bool = False


def request_profile(request):
    request.execution_policy.validate()
    if type(request.execution_policy) is SolHighWirePolicy:
        return sol_high(profile_from_contract(request.execution_policy.profile))
    if type(request.execution_policy) is not ProductionWirePolicy:
        raise ValueError('production_wire_policy_type')
    return None


def _qc_journal_authorization(budget):
    journal = budget.journal
    if journal is None or journal.identity.get('quality_comparison') is not True:
        return {}
    retained = journal.identity.get('retained_slots', {})
    if retained != budget.retained_slots:
        raise ValueError('production_qc_authorization_retained_budget_drift')
    return dict(quality_comparison=True, **({'retained_slots': deepcopy(retained)} if retained else {}))


def _qc_worker_identity(value, plan, scope, *, retry_enabled):
    if 'quality_comparison' not in value and 'retained_slots' not in value:
        return {}
    from app.services.model_execution_plan import INTEGRATED
    from app.services.quality_comparison_resume import map_retained_bindings, prefix_stages, validate_retained_slots

    if (value.get('quality_comparison') is not True or not retry_enabled or plan.topology != INTEGRATED
            or value.get('inherited_market_slot') is not None):
        raise ValueError('production_worker_qc_authorization_scope')
    identity = dict(quality_comparison=True)
    if 'retained_slots' in value:
        retained = value['retained_slots']
        validate_retained_slots(retained)
        stages = prefix_stages('INVESTMENT_DECISION' if any(
            row['stage'] == 'BUSINESS_CORE' for row in retained.values()) else 'BUSINESS_CORE')
        if (set(retained) != {slot.slot_id for slot in plan.slots if slot.stage in stages}
                or scope['slot_id'] in retained
                or map_retained_bindings(plan, retained.values()) != retained):
            raise ValueError('production_worker_qc_retained_plan_scope')
        identity['retained_slots'] = retained
    return identity


def request_from_frame(frame):
    base = {'contract', 'directory', 'binding', 'request_id', 'prompt_sha256', 'schema_sha256'}
    saved = frame.get('contract') == SAVED_B2_CONTRACT
    dynamic = frame.get('contract') == CONTRACT_V3
    extras = {'execution_policy', 'authorization_sha256'} | ({'execution_plan', 'slot_scope'} if dynamic else {'slot_scope'} if saved else set())
    if frame.get('contract') in (CONTRACT_V2, CONTRACT_V3, SAVED_B2_CONTRACT) and set(frame) == base | extras:
        policy = SolHighWirePolicy(**frame['execution_policy'])
        policy.validate()
        auth = Path(frame['directory']) / 'production-authorization.json'
        raw = auth.read_bytes()
        if sha256_bytes(raw) != frame['authorization_sha256']:
            raise ValueError('production_worker_authorization_drift')
        value = json.loads(raw)
        if any(value.get(k) != frame[k] for k in ('contract', 'request_id', 'prompt_sha256', 'schema_sha256', 'execution_policy')):
            raise ValueError('production_worker_profile_drift')
        if (value.get('model'), value.get('effort'), value.get('timeout')) != (policy.model, policy.effort, policy.timeout_seconds):
            raise ValueError('production_worker_model_drift')
        if saved:
            from app.services.research_artifact_budget import plain_path
            run_id = value.get('run_id')
            if (not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in {'.','..'}
                    or auth.parent.name != frame['request_id'] or not frame['request_id'].startswith(run_id + '-')):
                raise ValueError('saved_b2_worker_invocation_drift')
            root = plain_path(auth.parent.parent / 'saved-b2-journal' / run_id)
            plan = SavedB2InvocationPlan.model_validate_json(plain_path(root / 'plan.json').read_bytes())
            ticker = value['panel']
            scope = plan.slot(ticker)
            key = digest(ticker)
            ordinal = value['ordinal']
            if type(ordinal) is not int or not 1 <= ordinal <= plan.maximum_attempts_per_target:
                raise ValueError('saved_b2_worker_attempt_scope')
            intent_name = key + (f'.attempt-{ordinal}' if plan.maximum_attempts_per_target == 3 else '') + '.intent.json'
            intent = json.loads(plain_path(root / intent_name).read_bytes())
            if ordinal > 1:
                from app.services.model_timeout_retry import validate_timeout
                for prior in range(1, ordinal):
                    previous_intent = json.loads(plain_path(root / (key + f'.attempt-{prior}.intent.json')).read_bytes())
                    proof = json.loads(plain_path(root / (key + f'.attempt-{prior}.timeout.json')).read_bytes())
                    validate_timeout(proof, expected_timeout_seconds=300, execution_profile=plan.execution_profile)
                    if (proof['attempt_id'] != previous_intent['attempt_id']
                            or proof['prompt_sha256'] != scope['prompt_sha256']
                            or proof['schema_sha256'] != scope['schema_sha256']):
                        raise ValueError('saved_b2_worker_prior_timeout_drift')
            if (plan.invocation_run_id != run_id or value['market'] != plan.market
                    or plan.binding_sha256 != digest(frame['binding'])
                    or value['execution_plan_sha256'] != plan.sha256
                    or frame['slot_scope'] != scope or value['slot_scope'] != scope
                    or value['stage'] != 'B2' or policy.profile != plan.execution_profile
                    or value['maximum'] != len(plan.targets) * plan.maximum_attempts_per_target
                    or value['payload_sha256'] != scope['payload_sha256']
                    or any(scope[k] != frame[k] for k in ('prompt_sha256', 'schema_sha256'))
                    or intent != dict(slot_scope=scope, attempt_id=frame['request_id'],
                                      physical_call=value['physical_call'],
                                      **({'ordinal':ordinal} if plan.maximum_attempts_per_target == 3 else {}))
                    or not 1 <= value['physical_call'] <= len(plan.targets) * plan.maximum_attempts_per_target
                    or (root / (key + '.outcome.json')).exists()):
                raise ValueError('saved_b2_worker_plan_or_journal_drift')
        if dynamic:
            from app.services.model_execution_plan import ModelExecutionPlan, validate_slot_scope
            plan = ModelExecutionPlan.from_dict(frame['execution_plan'])
            scope = frame['slot_scope']
            if policy.profile != plan.execution_profile:
                raise ValueError('production_worker_execution_profile_plan_mismatch')
            validate_slot_scope(plan, scope)
            inherited = value.get('inherited_market_slot')
            retry_enabled = 'timeout_retry_cap' in value or 'b2_retry_policy' in value
            qc_identity = _qc_worker_identity(value, plan, scope, retry_enabled=retry_enabled)
            physical_slots = len(plan.slots)
            if inherited is not None:
                from app.services.model_invocation_journal import read_invocation_journal
                from app.services.research_artifact_budget import plain_path

                market_slots = [slot.slot_id for slot in plan.slots if slot.stage == 'MARKET']
                if market_slots != [inherited] or scope['market'] != 'kr' or scope['stage'] == 'MARKET':
                    raise ValueError('production_worker_invalid_inherited_market_slot')
                journal = plain_path(auth.parent.parent / 'invocation-ledger' / plan.cohort.run_id / 'events.jsonl')
                identity = dict(contract='model-invocation-journal-v1', plan_sha256=plan.sha256,
                    maximum=value['maximum'], inherited_market_slot=inherited)
                state = read_invocation_journal(journal.read_bytes(), identity)
                if (state['stopped'] or set(state['inherited']) != {inherited}
                        or state['bound'].get(scope['slot_id']) != scope
                        or state['used'] - state['accepted'].keys() != {scope['slot_id']}
                        or len(state['used']) != value['physical_call']):
                    raise ValueError('production_worker_inherited_market_journal_drift')
                physical_slots -= 1
            if (value.get('slot_scope') != frame['slot_scope'] or value.get('execution_plan_sha256') != plan.sha256
                    or value.get('payload_sha256') != frame['slot_scope']['payload_sha256']
                    or value.get('planned_slots') != len(plan.slots)
                    or type(value.get('maximum')) is not int or value['maximum'] < physical_slots
                    or not 1 <= value.get('physical_call', 0) <= value['maximum']):
                raise ValueError('production_worker_dynamic_plan_or_budget_drift')
            if retry_enabled:
                from app.services.model_invocation_journal import read_invocation_journal
                from app.services.research_artifact_budget import plain_path

                from app.services.model_timeout_retry import b2_retry_binding, b2_retry_budget_bounds
                from app.services.model_invocation_journal import running_slots
                per_ticker = value.get('b2_retry_policy')
                cap = value.get('timeout_retry_cap', 0)
                retry_market = value.get('timeout_retry_market','us')
                kr_market_retry = (retry_market=='kr' and (cap==1 or per_ticker is not None)
                    and list(plan.cohort.market_subjects)==['kr'])
                slot_id = scope['slot_id']
                attempt = value['attempt']
                if (type(cap) is not int or (cap not in (1,2) if per_ticker is None else cap not in (0,1))
                        or per_ticker is not None and per_ticker != b2_retry_binding(plan,per_ticker['policy']) or inherited is not None
                        or retry_market not in ('us','kr')
                        or (list(plan.cohort.market_subjects) != ['us'] and not kr_market_retry)
                        or retry_market=='kr' and not kr_market_retry
                        or (not b2_retry_budget_bounds(per_ticker,retry_cap=cap,retry_market=retry_market)[0]
                            <= value['maximum'] <= per_ticker['maximum']+cap
                            if per_ticker else value['maximum'] != len(plan.slots)+cap)
                        or attempt != dict(attempt_id=frame['request_id'], ordinal=value['ordinal'],
                            prompt_sha256=frame['prompt_sha256'], schema_sha256=frame['schema_sha256'])):
                    raise ValueError('production_worker_timeout_attempt_authorization_drift')
                journal = plain_path(auth.parent.parent / 'invocation-ledger' / plan.cohort.run_id / 'events.jsonl')
                identity = dict(contract='model-invocation-journal-v1', plan_sha256=plan.sha256, maximum=value['maximum'])
                if per_ticker:
                    identity['b2_retry_policy']=per_ticker
                if cap:
                    identity['timeout_retry_cap']=cap
                if kr_market_retry:
                    identity['timeout_retry_market']='kr'
                identity.update(qc_identity)
                state = read_invocation_journal(journal.read_bytes(), identity)
                if (state['stopped'] or state['bound'].get(slot_id) != scope
                        or (qc_identity and set(state['inherited']) != set(qc_identity.get('retained_slots', {})))
                        or running_slots(state,per_ticker) != {slot_id}
                        or state['attempts'][slot_id][-1] != attempt
                        or len(state['timeouts'].get(slot_id, ())) != attempt['ordinal']-1
                        or state['physical_calls'] != value['physical_call']):
                    raise ValueError('production_worker_timeout_attempt_journal_drift')
    elif frame.get('contract') == CONTRACT and set(frame) == base:
        policy = ProductionWirePolicy()
    else:
        raise ValueError('production_model_worker_contract')
    return ProductionWireRequest(binding_from_json(frame['binding']), frame['request_id'],
        frame['prompt_sha256'], frame['schema_sha256'], policy,
        frame['slot_scope'] if dynamic or saved else None, saved or dynamic and ('timeout_retry_cap' in value or 'b2_retry_policy' in value))


def render_prompt(payload, stage):
    reject_test_only_production(payload)
    if set(payload) != {"prompt", "response_schema", "input"}:
        raise ValueError("production_native_payload_shape")
    if stage in {"MARKET", "CORE", "A", "B", "BUSINESS_CORE", "INVESTMENT_DECISION"}:
        delimiter = "\nFROZEN_CONTEXT:\n"
        if delimiter not in payload["prompt"] or json.loads(payload["prompt"].rsplit(delimiter, 1)[1]) != payload["input"]:
            raise ValueError("production_native_prompt_context_mismatch")
        return payload["prompt"].encode()
    if stage != "B2":
        raise ValueError("production_model_stage_not_authorized")
    return (payload["prompt"] + "\nFROZEN_CONTEXT:\n" + json.dumps(
        payload["input"], ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


class ModelPromptSizeExceeded(ValueError):
    """Payload-free diagnostic for a local rejection, before call accounting."""

    def __init__(self, *, prompt, schema, limit, market, stage, slot_scope):
        prefix, context = prompt.rsplit(b"\nFROZEN_CONTEXT:\n", 1)
        self.receipt = dict(
            market=market, stage=stage, subjects=list((slot_scope or {}).get("subjects", ())),
            prompt_bytes=len(prompt), limit_bytes=limit, schema_bytes=len(schema),
            instructions_bytes=len(prefix), context_bytes=len(context),
            model_transmitted=False, physical_call_consumed=False,
        )
        super().__init__(f"sol_high_input_exceeds_{limit // 1024}KiB")


def saved_b2_transport(*, binding, runtime_root, market, opening_session, invocation_run_id,
                       base_terminal_sha256, candidates, collection_end, secrets=(), spacing_root=None):
    """Freeze compatible original requests before permitting any worker invocation."""
    from app.services.production_b2_execution import _sol_authorization, verify_authorization
    from app.services.new_buyer_request_owner import provider_payload
    candidates = tuple(candidates)
    if not candidates:
        raise ValueError('saved_b2_candidates_empty')
    targets = []
    first = candidates[0][1]
    for request, auth, current in candidates:
        if (not _sol_authorization(auth)
                or auth.execution_profile != first.execution_profile or auth.generation_id != first.generation_id or auth.source_generation_id != first.source_generation_id):
            raise ValueError('saved_b2_base_generation_drift')
        verify_authorization(request, auth, **current, archived=True)
        payload = provider_payload(request, expected_request_sha256=auth.request_sha256)
        targets.append(SavedB2Target(ticker=auth.ticker, security_id=auth.security_id,
            payload_sha256=digest(payload), authorization_sha256=digest(auth.model_dump(mode='json')),
            prompt_sha256=sha256_bytes(render_prompt(payload, 'B2')),
            schema_sha256=sha256_bytes(encoded(payload['response_schema']))))
    profile = sol_high(profile_from_contract(first.execution_profile))
    plan = SavedB2InvocationPlan(
        **({'contract':('preopen-saved-b2-plan-v3' if profile == SOL_62_HIGH_V1 else 'preopen-saved-b2-plan-v2'),
            'execution_profile':profile.contract} if is_modern_sol_profile(profile) else {}),
        market=market, opening_session=opening_session, invocation_run_id=invocation_run_id,
        base_terminal_sha256=base_terminal_sha256, base_generation_id=first.generation_id,
        source_generation_id=first.source_generation_id, targets=tuple(targets), collection_end=collection_end,
        binding_sha256=digest(binding), qualification_sha256=binding['qualification_sha256'],
        executable_path_sha256=digest(str(binding['executable'])))
    root = Path(runtime_root).resolve()
    if any((p / '.git').exists() for p in (root, *root.parents)):
        raise ValueError('production_model_input_root_inside_repository')
    validate_binding(binding_from_json(binding), str(binding['executable']), profile=profile)
    budget = SavedB2CallBudget(plan, root)
    transport = OfficialProductionModelTransport(binding=binding, runtime_root=runtime_root,
        secrets=secrets, execution_profile=profile, call_budget=budget, spacing_root=spacing_root)
    transport.bind_cycle(market=market, run_id=invocation_run_id)
    return transport


class OfficialProductionModelTransport:
    def __init__(self, *, binding, runtime_root, secrets=(), worker_factory=asyncio.create_subprocess_exec,
                 execution_profile=None, call_budget=None, cohort_source_owner=None, spacing_root=None):
        self.execution_profile = sol_high(execution_profile) if execution_profile is not None else None
        if ((self.execution_profile is not None and type(call_budget) not in (SolHighCallBudget, SavedB2CallBudget))
                or (self.execution_profile is None and call_budget is not None)):
            raise ValueError('sol_high_explicit_shared_budget_required')
        self.call_budget = call_budget
        planned_profile = (call_budget.plan.execution_profile if call_budget is not None and call_budget.plan is not None else
            call_budget.saved_plan.execution_profile if type(call_budget) is SavedB2CallBudget else None)
        if planned_profile is not None and self.execution_profile.contract != planned_profile:
            raise ValueError('production_model_execution_profile_plan_mismatch')
        self.cohort_source_owner = cohort_source_owner
        if cohort_source_owner is not None and (call_budget is None or call_budget.plan is None):
            raise ValueError('explicit_dynamic_model_plan_required')
        self.binding = binding_from_json(binding)
        self.binding_json = binding
        self.runtime_root = Path(runtime_root).resolve()
        self.spacing_root = Path(spacing_root).resolve() if spacing_root is not None else self.runtime_root
        if any((p / '.git').exists() for p in (self.spacing_root, *self.spacing_root.parents)):
            raise ValueError('production_model_spacing_root_inside_repository')
        if any((p / ".git").exists() for p in (self.runtime_root, *self.runtime_root.parents)):
            raise ValueError("production_model_input_root_inside_repository")
        validate_binding(self.binding, str(self.binding.executable), profile=self.execution_profile)
        self.worker_factory = worker_factory
        self.secrets = tuple(s.encode() for s in secrets if isinstance(s, str) and len(s) >= 8)
        self.saved_plan = call_budget.saved_plan if type(call_budget) is SavedB2CallBudget else None
        self.observations = {}
        # Per-invocation cleanup witnesses survive the next panel's pre-dispatch
        # failure. They carry no dispatch or retry authority.
        self.worker_observations = {}
        self._worker_group_stop = False
        self.collection_deadline = (monotonic() + (self.saved_plan.collection_end - datetime.now(timezone.utc)).total_seconds()
            if self.saved_plan else None)
        self.cycle = None
        self.counts = {}
        self.total = 0
        self._spacing_lock = None

    def bind_cycle(self, *, market, run_id):
        if self.saved_plan and (market, run_id) != (self.saved_plan.market, self.saved_plan.invocation_run_id):
            raise ValueError('saved_b2_cycle_drift')
        if self.call_budget is not None and self.call_budget.plan is not None:
            if market not in self.call_budget.plan.cohort.market_subjects or run_id != self.call_budget.plan.cohort.run_id:
                raise ValueError('model_plan_run_or_market_drift')
            self.cycle = (market, run_id)
            # Diagnostics are cycle-local; the shared budget is deliberately untouched.
            self.counts, self.total = {}, 0
            return
        if market not in {"us", "kr"} or self.cycle is not None and self.cycle[1] == run_id:
            raise ValueError("production_model_cycle_binding")
        self.cycle = (market, run_id)
        self.counts, self.total = {}, 0

    async def request(self, payload, *, model, effort, timeout, stage="B2", panel=None, slot_scope=None,
                      deferred_retry=False):
        kwargs = dict(model=model, effort=effort, timeout=timeout, stage=stage, panel=panel, slot_scope=slot_scope)
        if self.saved_plan is not None:
            if deferred_retry and self.saved_plan.maximum_attempts_per_target != 3:
                raise ValueError('saved_b2_legacy_retry_forbidden')
            return await self._request_once(payload, **kwargs, retry=deferred_retry)
        from app.services.model_timeout_retry import stage_tail_retry, retry_limit
        binding = getattr(self.call_budget, 'b2_retry_policy', None)
        tail = stage_tail_retry(binding)
        if tail and stage != 'MARKET':
            try:
                return await self._request_once(payload, **kwargs, retry=deferred_retry)
            except ModelTransportError as exc:
                if getattr(exc, 'confirmed_timeout', None) is not None:
                    exc.deferred_retry_pending = self.call_budget.confirmed_timeout(exc.slot_id, exc.confirmed_timeout)
                raise
        if deferred_retry:
            raise ValueError('stage_tail_retry_not_enabled')
        if not getattr(self.call_budget, 'retry_enabled', False):
            return await self._request_once(payload, **kwargs)
        for attempt_index in range(1 + retry_limit(binding)):
            try:
                return await self._request_once(payload, **kwargs, retry=attempt_index > 0)
            except ModelTransportError as exc:
                if getattr(exc, 'confirmed_timeout', None) is None:
                    raise
                pending = self.call_budget.confirmed_timeout(exc.slot_id, exc.confirmed_timeout)
                if not pending:
                    raise
                if attempt_index >= retry_limit(binding):
                    raise ValueError('model_retry_policy_exhaustion_gap') from exc

    async def _wait_spacing(self):
        """Serialize new-profile calls and wait before intent/charge, using a monotonic clock."""
        if self.execution_profile is None or not is_modern_sol_profile(self.execution_profile):
            return
        runtime = runtime_policy_for_profile(self.execution_profile)
        call_reserve = runtime.timeout_seconds + runtime.worker_cleanup_seconds
        import fcntl
        from app.services.research_artifact_budget import plain_path
        from app.services.research_no_send_run import current_stage_timer

        spacing_root = getattr(self, 'spacing_root', self.runtime_root)
        spacing_root.mkdir(parents=True, exist_ok=True)
        path = plain_path(spacing_root / 'model-call-spacing-v2.json')
        lock_path = plain_path(spacing_root / 'model-call-spacing-v2.lock')
        lock = open(lock_path, 'a+b')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            lock.close()
            raise ValueError('model_spacing_concurrent_dispatch_forbidden')
        self._spacing_lock = lock
        try:
            if path.exists():
                record = json.loads(path.read_bytes())
                if (set(record) != {'contract', 'cleanup_monotonic', 'cleanup_at'}
                        or record['contract'] != 'model-call-spacing-v2'
                        or type(record['cleanup_monotonic']) not in (int, float)
                        or not math.isfinite(record['cleanup_monotonic']) or record['cleanup_monotonic'] < 0):
                    raise ValueError('model_spacing_receipt_invalid')
                elapsed = monotonic() - record['cleanup_monotonic']
                delay = max(0.0, runtime.minimum_spacing_seconds - max(0.0, elapsed))
                timer = current_stage_timer()
                if timer is not None:
                    timer.check()
                    if (getattr(timer, 'campaign_end', None) is not None
                            and timer.campaign_end - timer.loop.time() < delay + call_reserve + 1200):
                        raise ModelDeadlineBeforeDispatch('model_spacing_completion_reserve_required')
                if self.collection_deadline is not None and self.collection_deadline - monotonic() < delay + call_reserve:
                    raise ModelDeadlineBeforeDispatch('INSUFFICIENT_PREPARATION_WINDOW')
                if delay:
                    await asyncio.sleep(delay)
                if timer is not None:
                    timer.check()
        except BaseException:
            self._release_spacing()
            raise

    def _release_spacing(self, *, completed=False):
        lock, self._spacing_lock = self._spacing_lock, None
        if lock is None:
            return
        try:
            if completed:
                # The lane remains held through fsync/replace; the next request cannot race cleanup.
                import os
                spacing_root = getattr(self, 'spacing_root', self.runtime_root)
                target = spacing_root / 'model-call-spacing-v2.json'
                temporary = spacing_root / ('model-call-spacing-' + uuid.uuid4().hex + '.tmp')
                with temporary.open('xb') as file:
                    file.write(encoded(dict(contract='model-call-spacing-v2', cleanup_monotonic=monotonic(),
                        cleanup_at=datetime.now(timezone.utc).isoformat())))
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, target)
        finally:
            lock.close()

    async def _request_once(self, payload, *, model, effort, timeout, stage, panel, slot_scope, retry=False):
        await self._wait_spacing()
        try:
            return await self._request_once_spaced(payload, model=model, effort=effort, timeout=timeout,
                stage=stage, panel=panel, slot_scope=slot_scope, retry=retry)
        finally:
            self._release_spacing()

    async def _request_once_spaced(self, payload, *, model, effort, timeout, stage, panel, slot_scope, retry=False):
        if self._worker_group_stop:
            raise ModelTransportError(WORKER_GROUP_UNCONFIRMED)
        self.observations.pop(panel, None)
        reject_test_only_production(payload)
        expected = ('gpt-5.6-sol', 'xhigh', 600) if self.execution_profile is None else (
            self.execution_profile.model, self.execution_profile.effort, self.execution_profile.timeout_seconds)
        if (model, effort, timeout) != expected or self.cycle is None:
            raise ValueError("production_model_contract_not_bound")
        validate_binding(self.binding, str(self.binding.executable), profile=self.execution_profile)
        dynamic = self.call_budget is not None and self.call_budget.plan is not None
        saved = self.saved_plan is not None
        frozen_market = self.cycle[0] if dynamic or saved else None
        payload_sha256 = digest(payload)
        if saved:
            if stage != 'B2' or slot_scope is not None or (retry and self.saved_plan.maximum_attempts_per_target != 3):
                raise ValueError('saved_b2_only')
            slot_scope = self.saved_plan.slot(panel)
        if dynamic:
            slot_scope = self.call_budget.resolve_scope(panel, stage, payload_sha256, slot_scope)
            if not isinstance(slot_scope, dict):
                raise ValueError('frozen_model_slot_scope_required')
            if (retry and stage in ('CORE', 'BUSINESS_CORE') and getattr(self.call_budget, 'split_core', False)
                    and slot_scope['slot_id'] not in self.call_budget.b2_retry_policy['core_recovery_slots']):
                raise ValueError('production_core_retry_requires_frozen_singleton_slot')
        identity = (stage, slot_scope['slot_id']) if dynamic else (stage, payload_sha256)
        ordinal = self.counts.get(identity, 0) + 1
        if saved and self.saved_plan.maximum_attempts_per_target == 3:
            if ordinal != len(self.call_budget.journal._intents(panel)) + 1:
                raise ValueError('saved_b2_attempt_restart_not_allowed')
        retry_cap = getattr(self.call_budget,'timeout_retry_cap',0)
        retry_enabled = getattr(self.call_budget,'retry_enabled',False)
        if retry_enabled:
            from app.services.research_no_send_run import current_stage_timer
            if current_stage_timer() is None:
                raise ValueError('production_model_retry_requires_campaign_timer')
        maximum = self.call_budget.maximum if self.execution_profile else (90 if self.cycle[0] == "us" else 54)
        from app.services.model_timeout_retry import slot_attempt_limit
        limit = (slot_attempt_limit(self.call_budget.b2_retry_policy, slot_scope['slot_id'])
                 if retry_enabled and self.call_budget.b2_retry_policy else
                 self.saved_plan.maximum_attempts_per_target if saved else 1 + bool(retry_enabled))
        if (ordinal > (limit if self.execution_profile else 3) or self.total >= maximum
                or (retry_enabled or saved) and (ordinal > 1) != bool(retry)):
            raise ValueError("production_model_call_budget_exhausted")
        prompt, schema = render_prompt(payload, stage), encoded(payload["response_schema"])
        if any(secret in prompt or secret in schema for secret in self.secrets):
            raise ValueError("production_model_input_secret_detected")
        if self.execution_profile:
            prompt_limit = sol_prompt_limit_bytes(frozen_market)
            ledger = getattr(self.call_budget, 'run_ledger', None)
            if getattr(ledger, 'identity', {}).get('quality_first_attempt_cap') is not None:
                prompt_limit = min(prompt_limit, 512 * 1024)
            if len(prompt) > prompt_limit:
                raise ModelPromptSizeExceeded(prompt=prompt, schema=schema, limit=prompt_limit,
                    market=self.cycle[0], stage=stage, slot_scope=slot_scope)
            if len(schema) > DEFAULT_SOL_INPUT_BYTES:
                raise ValueError('sol_high_schema_exceeds_384KiB')
        if saved and (payload_sha256 != slot_scope['payload_sha256']
                or sha256_bytes(prompt) != slot_scope['prompt_sha256'] or sha256_bytes(schema) != slot_scope['schema_sha256']):
            raise ValueError('saved_b2_payload_drift')
        policy = SolHighWirePolicy.for_profile(self.execution_profile) if self.execution_profile else ProductionWirePolicy()
        contract = CONTRACT_V2 if self.execution_profile else CONTRACT
        path = self.runtime_root / (self.cycle[1] + "-" + uuid.uuid4().hex)
        from app.services.research_artifact_budget import (
            ArtifactCapacityError, active_budget, CLI_WORK_ALLOWANCE, MODEL_RESULT_ALLOWANCE,
        )
        artifacts = active_budget()
        if artifacts is not None:
            artifacts.declare_cli_context(path,getattr(self.binding,'auth_source',None),
                qualified_cli=self.binding.executable if sys.platform=='darwin'
                and type(self.binding) is CurrentOfficialCodexBinding else None)
            artifacts.check(path=path, added_work=len(prompt)+len(schema)+CLI_WORK_ALLOWANCE+MODEL_RESULT_ALLOWANCE,
                added_result=MODEL_RESULT_ALLOWANCE, role='scratch')
        if self.execution_profile:
            if dynamic:
                self.call_budget.plan.cohort.verify_source_owner(self.cohort_source_owner)
                if not isinstance(slot_scope, dict) or slot_scope.get('market') != self.cycle[0]:
                    raise ValueError('model_slot_market_cycle_drift')
                contract = CONTRACT_V3
            from app.services.research_no_send_run import core_recovery_has_time, current_stage_timer
            if (timer := current_stage_timer()) is not None:
                timer.check()
            if getattr(self, 'exact_research_model_window', False):
                from app.services.exact_research_window import require_model_window, ExactResearchModelWindowInsufficient
                try:
                    require_model_window(timer)
                except ExactResearchModelWindowInsufficient as exc:
                    if is_modern_sol_profile(self.execution_profile):
                        raise ModelDeadlineBeforeDispatch('EXACT_RESEARCH_MODEL_WINDOW_INSUFFICIENT') from exc
                    raise
            if is_modern_sol_profile(self.execution_profile) and timer is not None and not core_recovery_has_time():
                raise ModelDeadlineBeforeDispatch('model_completion_reserve_required')
            if dynamic and 'core_recovery' in slot_scope and not core_recovery_has_time():
                raise CoreRecoveryDeadlineBeforeDispatch('core_recovery_completion_reserve_required')
            attempt = dict(attempt_id=path.name, ordinal=ordinal, prompt_sha256=sha256_bytes(prompt),
                schema_sha256=sha256_bytes(schema)) if retry_enabled else None
            extra = dict(attempt=attempt) if attempt is not None else {}
            if saved:
                if timer is not None:
                    raise ValueError('saved_b2_regular_campaign_forbidden')
                if self.collection_deadline - monotonic() < timeout + 30:
                    raise ValueError('INSUFFICIENT_PREPARATION_WINDOW')
                extra = dict(attempt=path.name)
                contract = SAVED_B2_CONTRACT
                self.observations[panel] = dict(worker_dispatched=False, cli_started=None)
            physical_call = self.call_budget.consume(panel, stage, payload_sha256, slot_scope=slot_scope, **extra)
        else:
            timer = None
            physical_call = self.total + 1
        self.counts[identity], self.total = ordinal, self.total + 1
        inputs = path / "approved-input"
        inputs.mkdir(parents=True, exist_ok=False, mode=0o700)
        durable_bytes(inputs / "prompt.txt", prompt, exclusive=True)
        durable_bytes(inputs / "provider-wire-schema.json", schema, exclusive=True)
        frame = dict(contract=contract, directory=str(path), binding=self.binding_json,
            request_id=path.name, prompt_sha256=sha256_bytes(prompt), schema_sha256=sha256_bytes(schema))
        authorization = dict(contract=contract,
            purpose=policy.purpose, run_id=self.cycle[1], market=self.cycle[0], stage=stage,
            payload_sha256=payload_sha256, ordinal=ordinal, physical_call=physical_call, maximum=maximum,
            model=model, effort=effort, timeout=timeout, semantic_retry_allowed=False,
            prompt_sha256=frame["prompt_sha256"], schema_sha256=frame["schema_sha256"])
        if self.execution_profile:
            authorization.update(request_id=frame['request_id'], panel=panel, execution_policy=asdict(policy))
        if saved:
            authorization.update(slot_scope=slot_scope, execution_plan_sha256=self.saved_plan.sha256)
        if dynamic:
            authorization.update(slot_scope=slot_scope, execution_plan_sha256=self.call_budget.plan.sha256,
                planned_slots=len(self.call_budget.slots), remaining_invocations=self.call_budget.maximum-physical_call)
            authorization.update(_qc_journal_authorization(self.call_budget))
            if self.call_budget.inherited_market_slot is not None:
                authorization['inherited_market_slot'] = self.call_budget.inherited_market_slot
            if retry_cap:
                authorization.update(timeout_retry_cap=retry_cap, attempt=attempt)
                if getattr(self.call_budget,'retry_market','us')=='kr':
                    authorization['timeout_retry_market']='kr'
            if getattr(self.call_budget,'b2_retry_policy',None):
                authorization.update(b2_retry_policy=self.call_budget.b2_retry_policy, attempt=attempt)
                if getattr(self.call_budget,'retry_market','us')=='kr':
                    authorization['timeout_retry_market']='kr'
        durable_json(path / "production-authorization.json", authorization, exclusive=True)
        if self.execution_profile:
            frame.update(execution_policy=asdict(policy), authorization_sha256=sha256_bytes(
                (path / 'production-authorization.json').read_bytes()))
        if saved:
            frame.update(slot_scope=slot_scope)
        if dynamic:
            frame.update(execution_plan=self.call_budget.plan.to_dict(), slot_scope=slot_scope)
        env = {k: os.environ[k] for k in ("PATH", "HOME", "CODEX_HOME", "TMPDIR", "LANG") if k in os.environ}
        from app.services.codex_runtime_binding import parent_environment
        if type(self.binding) is CurrentOfficialCodexBinding:
            env=parent_environment(self.binding,env)
        env.update(PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", THESIS_MONITOR_ENV_FILE="",
            DATABASE_URL="sqlite://", NOTIFICATION_DRY_RUN="true", ENABLE_LIVE_PROVIDERS="false",
            UNIFIED_SNAPSHOT_ENABLED="false")
        if artifacts is not None:
            env['THESIS_MONITOR_BOUNDED_RESEARCH_RECEIPT'] = '1'
        # The CLI keeps its own exact timeout; the parent only bounds worker setup and cleanup.
        worker_timeout = timeout
        if timer is not None:
            self.call_budget.run_ledger.worker_binding()
            timer.switch('worker')
            worker_timeout = timeout+timer.deadline['overhead_seconds']
        parent_start = monotonic()
        parent_at = datetime.now(timezone.utc).isoformat()
        if saved:
            worker_timeout = min(timeout + 30, self.collection_deadline - parent_start)
            if worker_timeout <= 0:
                raise ValueError('INSUFFICIENT_PREPARATION_WINDOW')
        parent_deadline = parent_start + worker_timeout
        if timer is not None and (campaign_end := getattr(timer, 'campaign_end', None)) is not None:
            parent_deadline = min(parent_deadline, campaign_end)
        # Reserve cleanup only from the existing setup/cleanup overhead. The
        # CLI's 600-second limit and the parent/campaign deadlines stay fixed.
        overhead = max(0, parent_deadline - parent_start - timeout)
        work_deadline = parent_deadline - min(WORKER_GROUP_CLEANUP_SECONDS, overhead)
        # Worker evidence goes to bounded files. Unread stdout/stderr pipes
        # would let a surviving descendant hide a completed leader's exit.
        from app.services.exact_research_lease import exact_research_spawn_options
        spawn = self.worker_factory(sys.executable, "-B", "-m", "app.jobs.production_model_worker",
            cwd=ROOT, env=env, start_new_session=True, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            **exact_research_spawn_options(env))
        # Cancellation during spawn can leave no process handle in the caller.
        observation = self.observations.setdefault(panel, {})
        observation['worker_dispatched'] = None
        try:
            process = await asyncio.wait_for(spawn, max(0, work_deadline - monotonic()))
        except BaseException as exc:
            if (isinstance(exc, OSError) and exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOEXEC)
                    and exc.filename in (sys.executable, ROOT, str(ROOT))):
                # POSIX reported a failure of the requested executable or working directory.
                observation['worker_dispatched'] = False
            else:
                self._worker_group_stop = True
                observation.update(execution_integrity=WORKER_GROUP_UNCONFIRMED,
                                   worker_group_cleanup_status='SPAWN_WITHOUT_HANDLE')
            self._observe(path, panel, frame, parent_at, parent_start, worker_timeout, worker=None,
                timeout_layer='PARENT' if isinstance(exc,TimeoutError) else None)
            raise
        observation['worker_dispatched'] = True
        owned = self._worker_session_matches(process.pid)
        timeout_layer = None
        interrupted = None
        group_reaped = None
        try:
            try:
                if owned is False:
                    raise ModelTransportError(WORKER_GROUP_UNCONFIRMED)
                if saved:
                    durable_json(path/'worker-dispatch.json', dict(request_id=path.name,
                        worker_dispatched=True, parent_dispatched_at=parent_at), exclusive=True)
                remaining = max(0, work_deadline - monotonic())
                await asyncio.wait_for(self._communicate(process, encoded(frame), artifacts, path), remaining)
            except BaseException as exc:
                interrupted = exc
                timeout_layer = 'PARENT' if isinstance(exc, TimeoutError) else None
            try:
                group_reaped, group_status = await self._reap_worker_group(process, owned, parent_deadline)
            except asyncio.CancelledError as exc:
                group_status = 'CHECK_INTERRUPTED'
                if interrupted is None:
                    interrupted = exc
            integrity = 'CONFIRMED' if group_reaped is True else WORKER_GROUP_UNCONFIRMED
            self._worker_group_stop = group_reaped is not True
            observation.update(worker_group_reaped=group_reaped, worker_group_cleanup_status=group_status,
                execution_integrity=integrity, worker_group_checked_at=datetime.now(timezone.utc).isoformat())
            raw_path = path / "raw-output.json"
            try:
                raw = raw_path.read_bytes() if raw_path.is_file() and not raw_path.is_symlink() else b""
                durable_json(path / 'parent-exit.json', dict(
                    status='INTERRUPTED' if interrupted is not None else 'WORKER_EXITED',
                    child_reaped=process.returncode is not None, returncode=process.returncode,
                    raw_sha256=sha256_bytes(raw), raw_bytes=len(raw), worker_pid=process.pid,
                    worker_group_reaped=group_reaped, worker_group_cleanup_status=group_status,
                    execution_integrity=integrity, original_error=type(interrupted).__name__ if interrupted else None),
                    exclusive=True)
            except (ArtifactCapacityError, OSError):
                if interrupted is None:
                    raise
            if interrupted is not None:
                raise interrupted
            if timer is not None and group_reaped is True:
                timer.switch('local')
            if process.returncode == PREFLIGHT_REJECT_EXIT:
                if authorization.get('quality_comparison') is True:
                    from app.services.quality_comparison_failure import WORKER_PRE_CLI_REJECTED

                    raise ModelTransportError(WORKER_PRE_CLI_REJECTED)
                raise ValueError("production_official_transport_boundary_reject")
            if process.returncode != 0:
                raise ModelTransportError("WORKER_NONZERO")
            receipt_path = path / "transport-receipt.json"
            receipt = json.loads(receipt_path.read_bytes()) if receipt_path.exists() else {"error_code": "WORKER_FAILED"}
            if receipt.get("status") != "PASS":
                code = receipt.get("error_code")
                if self.execution_profile and code in {'MODEL_ENTITLEMENT_OR_QUOTA_UNAVAILABLE',
                        'MODEL_AUTHENTICATION_FAILED','MODEL_WORKSPACE_MISMATCH'}:
                    error=ModelTransportError(code)
                    error.diagnosis=receipt.get('diagnosis')
                    error.cli_returncode=receipt.get('cli_returncode')
                    error.worker_returncode=process.returncode
                    raise error
                if code in {"TRANSPORT_TIMEOUT", "PROCESS_NONZERO", "PROCESS_START_FAILED", "WORKER_FAILED"}:
                    error=ModelTransportError(code)
                    error.diagnosis=receipt.get('diagnosis')
                    error.cli_returncode=receipt.get('cli_returncode')
                    error.worker_returncode=process.returncode
                    if (retry_enabled or saved and self.saved_plan.maximum_attempts_per_target == 3) and code == 'TRANSPORT_TIMEOUT' and group_reaped is True:
                        from app.services.model_timeout_retry import confirmed_timeout

                        error.confirmed_timeout = confirmed_timeout(path, worker_pid=process.pid,
                            worker_returncode=process.returncode, receipt=receipt,
                            prompt_sha256=frame['prompt_sha256'], schema_sha256=frame['schema_sha256'],
                            frozen_market=frozen_market, timeout_seconds=timeout,
                            execution_profile=self.execution_profile)
                        if error.confirmed_timeout is None:
                            raise ModelTransportError('RECONCILIATION_REQUIRED') from error
                        error.slot_id = panel if saved else slot_scope['slot_id']
                    raise error
                if code not in {"FINAL_OUTPUT_EMPTY", "FINAL_OUTPUT_MALFORMED"}:
                    raise ValueError("production_official_transport_boundary_reject")
            if group_reaped is not True:
                # Preserve the raw file and underlying transport receipt for
                # review. Neither canonical acceptance nor a retry is safe.
                raise ModelTransportError('RECONCILIATION_REQUIRED')
            if self.execution_profile:
                from app.services.official_codex_shadow_transport_service import command_prefix
                proof = receipt.get('transport', {})
                expected_command = [str(self.binding.executable), *command_prefix(self.execution_profile),
                    '--output-schema', str(inputs / 'provider-wire-schema.json'), '-o', str(raw_path), '-']
                if (len(raw) > 128 * 1024 or proof.get('execution_policy') != asdict(policy)
                        or proof.get('command') != expected_command
                        or proof.get('request_id') != frame['request_id']
                        or proof.get('qualification_sha256') != self.binding.qualification_sha256
                        or proof.get('prompt_sha256') != frame['prompt_sha256']
                        or proof.get('schema_sha256') != frame['schema_sha256']):
                    raise ValueError('sol_high_worker_receipt_drift_or_output_limit')
                if (dynamic or saved) and proof.get('model_plan_scope') != slot_scope:
                    raise ValueError('sol_high_worker_slot_receipt_drift')
                if (dynamic and stage == 'B2' and 'original_authorization_sha256' in slot_scope
                        and (not raw or proof.get('raw_sha256') != sha256_bytes(raw)
                             or type(proof.get('raw_bytes')) is not int or proof['raw_bytes'] != len(raw)
                             or type(proof.get('cli_returncode')) is not int or proof['cli_returncode'] != 0
                             or (proof.get('input_boundary') or {}).get('state')
                             != 'DECLARED_INPUT_WITH_DOCUMENTED_RUNTIME_LIMITS')):
                    raise ValueError('production_b2_worker_original_raw_drift')
            if artifacts is not None:
                artifacts.check(path=path)
            return raw
        finally:
            from app.services.model_runtime_retention import record_invocation_cleanup

            cleanup = record_invocation_cleanup(path, worker_pid=process.pid,
                worker_reaped=group_reaped is True and process.returncode is not None)

            self._observe(path, panel, frame, parent_at, parent_start, worker_timeout, worker=process,
                timeout_layer=timeout_layer, cleanup=cleanup)
            if group_reaped is True and process.returncode is not None:
                self._release_spacing(completed=True)

    @staticmethod
    async def _communicate(process, frame, artifacts, path):
        if artifacts is None:
            await process.communicate(frame)
            return
        task = asyncio.create_task(process.communicate(frame))
        try:
            while not (await asyncio.wait({task}, timeout=5))[0]:
                artifacts.check(path=path)
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    def _worker_session_matches(pid):
        if type(pid) is not int or pid <= 1 or pid == os.getpgrp():
            return False
        try:
            return os.getpgid(pid) == pid and os.getsid(pid) == pid
        except ProcessLookupError:
            return None
        except OSError:
            return False

    async def _reap_worker_group(self, process, owned, deadline):
        """Signal only the new session observed for this launch, then prove it absent."""
        pgid = process.pid
        if owned is False:
            return None, 'GROUP_IDENTITY_UNCONFIRMED'
        stop = min(deadline, monotonic() + WORKER_GROUP_CLEANUP_SECONDS)
        signalled = False
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                if process.returncode is not None:
                    return True, 'REAPED' if signalled else 'ALREADY_ABSENT'
            except OSError:
                return None, 'GROUP_PROBE_UNAVAILABLE'
            else:
                if not signalled:
                    if owned is not True or self._worker_session_matches(pgid) is False:
                        return None, 'GROUP_IDENTITY_UNCONFIRMED'
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        if process.returncode is not None:
                            return True, 'ALREADY_ABSENT'
                    except OSError:
                        return None, 'GROUP_SIGNAL_UNAVAILABLE'
                    signalled = True
                    continue  # Check once immediately even at the hard deadline.
            remaining = stop - monotonic()
            if remaining <= 0:
                return False, 'GROUP_OR_LEADER_STILL_PRESENT'
            # asyncio's subprocess watcher reaps the group leader independently.
            await asyncio.sleep(min(0.025, remaining))

    def _observe(self, path, panel, frame, parent_at, parent_start, parent_limit, *, worker, timeout_layer, cleanup=None):
        """Only local, structured timing and status metadata leave the worker directory."""
        if not frame.get('slot_scope'):
            return
        try:
            def read(name):
                f = path / name
                return json.loads(f.read_bytes()) if f.is_file() and not f.is_symlink() else {}
            end = read('market-cli-exit.json')
            parent = read('parent-exit.json')
            group = self.observations[panel]
            auth = read('production-authorization.json')
            observation = dict(stage=auth['stage'], panel=panel, subjects=frame['slot_scope']['subjects'],
                attempt=auth['ordinal'], request_sha256=auth['payload_sha256'], parent_limit_seconds=parent_limit,
                base_generation_id=self.saved_plan.base_generation_id if self.saved_plan else auth['run_id'],
                worker_group_reaped=group.get('worker_group_reaped'),
                worker_group_checked_at=group.get('worker_group_checked_at'),
                worker_group_cleanup_status=group.get('worker_group_cleanup_status'),
                execution_integrity=group.get('execution_integrity'),
                worker_dispatched=group.get('worker_dispatched'),
                cli_started=end.get('process_started'),
                invocation=frame['request_id'], prompt_sha256=frame['prompt_sha256'], schema_sha256=frame['schema_sha256'],
                parent_dispatched_at=parent_at, elapsed_seconds=round(monotonic()-parent_start,3),
                worker_returncode=worker.returncode if worker else None, worker_reaped=parent.get('child_reaped'),
                cleanup_status=(cleanup or {}).get('status'), timeout_layer=timeout_layer or ('CLI' if end.get('timed_out') else None),
                raw_bytes=parent.get('raw_bytes'), raw_sha256=parent.get('raw_sha256'),
                remote_completion_and_billing='UNOBSERVED')
            for k in ('cli_returncode','cli_started_at','ended_at','first_stdout_seconds','first_stderr_seconds',
                      'observation_resolution_seconds','first_event','last_event','completed_turns'):
                observation[k] = end.get(k)
            receipt = read('transport-receipt.json')
            if self.saved_plan:
                code = receipt.get('error_code')
                if timeout_layer == 'PARENT':
                    code = 'PARENT_TIMEOUT'
                elif worker is not None and worker.returncode not in (None, 0, PREFLIGHT_REJECT_EXIT):
                    code = 'WORKER_NONZERO'
                observation['transport_error_code'] = code if code in {
                    'PARENT_TIMEOUT', 'WORKER_NONZERO', 'WORKER_FAILED', 'PROCESS_NONZERO', 'PROCESS_START_FAILED',
                    'TRANSPORT_TIMEOUT', 'MODEL_ENTITLEMENT_OR_QUOTA_UNAVAILABLE', 'MODEL_AUTHENTICATION_FAILED',
                    'MODEL_WORKSPACE_MISMATCH', 'FINAL_OUTPUT_EMPTY', 'FINAL_OUTPUT_MALFORMED',
                } else None
                observation['collection_end'] = self.saved_plan.collection_end.isoformat()
            diagnosis = receipt.get('diagnosis') or {}
            observation.update(provider_diagnosis=diagnosis.get('classification')
                if diagnosis.get('classification') in {'MODEL_CLIENT_ACCOUNT_COMBINATION_UNSUPPORTED','AUTH_WORKSPACE_MISMATCH',
                'AUTHENTICATION_FAILURE','QUOTA_OR_RATE_LIMIT','PROCESS_ERROR_UNCLASSIFIED'} else 'UNOBSERVED')
            if observation['cli_started'] is None:
                if isinstance(receipt.get('process_started'), bool):
                    observation['cli_started'] = receipt['process_started']
                elif observation['worker_dispatched'] is False or observation['worker_returncode'] == PREFLIGHT_REJECT_EXIT:
                    observation['cli_started'] = False
            self.observations[panel] = observation
            self.worker_observations[frame['request_id']] = deepcopy(observation)
            durable_json(path / 'worker-observation.json', observation, exclusive=True)
        except Exception:
            # An optional timing receipt must never replace the result or its original exception.
            pass


def _saved_b2_attempt_observation(runtime_root, invocation_run_id, ticker, *, ordinal_override=None):
    """Read local physical witnesses even after an interruption before opening reconciliation."""
    import re
    from app.services.research_artifact_budget import plain_path
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}', invocation_run_id):
        raise ValueError('saved_b2_invocation_identity')
    root = plain_path(Path(runtime_root))
    journal = root / 'saved-b2-journal' / invocation_run_id
    plan_path = plain_path(journal / 'plan.json')
    if not plan_path.is_file():
        return dict(worker_dispatched=False, cli_started=False)
    plan = SavedB2InvocationPlan.model_validate_json(plan_path.read_bytes())
    ordinal = 1
    if plan.maximum_attempts_per_target == 3:
        ordinal = max((n for n in range(1,4) if plain_path(journal / (digest(ticker)+f'.attempt-{n}.intent.json')).is_file()), default=0)
    if ordinal_override is not None:
        if type(ordinal_override) is not int or not 1 <= ordinal_override <= ordinal:
            raise ValueError('saved_b2_observation_ordinal')
        ordinal = ordinal_override
    intent_path = plain_path(journal / (digest(ticker)+(f'.attempt-{ordinal}' if plan.maximum_attempts_per_target == 3 else '')+'.intent.json'))
    if not intent_path.is_file():
        return dict(worker_dispatched=False, cli_started=False)
    intent = json.loads(intent_path.read_bytes())
    attempt = intent['attempt_id']
    if (plan.invocation_run_id != invocation_run_id or plan.slot(ticker) != intent['slot_scope']
            or not re.fullmatch(re.escape(invocation_run_id)+r'-[a-f0-9]{32}', attempt)):
        raise ValueError('saved_b2_observation_scope_drift')
    directory = plain_path(root / attempt)
    observed = plain_path(directory / 'worker-observation.json')
    if observed.is_file():
        row = json.loads(observed.read_bytes())
        allowed = {'worker_dispatched','cli_started','invocation','prompt_sha256','schema_sha256',
            'subjects','attempt','request_sha256','parent_limit_seconds',
            'parent_dispatched_at','elapsed_seconds','worker_returncode','worker_reaped','worker_group_reaped','worker_group_checked_at','cleanup_status',
            'worker_group_cleanup_status','execution_integrity',
            'timeout_layer','raw_bytes','raw_sha256','remote_completion_and_billing','cli_returncode','cli_started_at',
            'ended_at','first_stdout_seconds','first_stderr_seconds','observation_resolution_seconds',
            'first_event','last_event','completed_turns','base_generation_id','collection_end','transport_error_code','provider_diagnosis','stage','panel'}
        if (set(row)-allowed or row['invocation']!=attempt or row['panel']!=ticker
                or row.get('base_generation_id')!=plan.base_generation_id
                or row.get('stage')!='B2' or row.get('subjects')!=[ticker] or row.get('attempt')!=ordinal
                or row.get('request_sha256')!=intent['slot_scope']['payload_sha256']
                or row['prompt_sha256']!=intent['slot_scope']['prompt_sha256']
                or row['schema_sha256']!=intent['slot_scope']['schema_sha256']):
            raise ValueError('saved_b2_observation_binding')
        return row
    dispatched = plain_path(directory/'worker-dispatch.json')
    cli = plain_path(directory/'market-cli-exit.json')
    return dict(worker_dispatched=True if dispatched.is_file() else None,
                cli_started=json.loads(cli.read_bytes())['process_started'] if cli.is_file() else None)

def saved_b2_observation(runtime_root, invocation_run_id, ticker):
    """Last-attempt witness plus actual v2 physical totals, never inferred model usage."""
    from app.services.research_artifact_budget import plain_path
    last = _saved_b2_attempt_observation(runtime_root, invocation_run_id, ticker)
    root = plain_path(Path(runtime_root) / 'saved-b2-journal' / invocation_run_id)
    plan_path = plain_path(root / 'plan.json')
    if not plan_path.is_file():
        return last
    plan = SavedB2InvocationPlan.model_validate_json(plan_path.read_bytes())
    if plan.maximum_attempts_per_target == 1:
        return last
    ordinals = [n for n in range(1,4) if plain_path(root / (digest(ticker)+f'.attempt-{n}.intent.json')).is_file()]
    if ordinals != list(range(1,len(ordinals)+1)):
        raise ValueError('saved_b2_observation_attempt_gap')
    observed = [_saved_b2_attempt_observation(runtime_root, invocation_run_id, ticker, ordinal_override=n)
                for n in ordinals]
    return dict(last, physical_attempts=len(observed),
        worker_dispatched_count=sum(row.get('worker_dispatched') is True for row in observed),
        cli_started_count=sum(row.get('cli_started') is True for row in observed),
        worker_dispatch_unobserved_count=sum(row.get('worker_dispatched') is None for row in observed))


def saved_b2_completed_raw(runtime_root, invocation_run_id, authorization):
    """Check the original successful bounded worker receipt before recovering its exact bytes."""
    from app.services.official_codex_shadow_transport_service import command_prefix
    from app.services.research_artifact_budget import plain_path
    obs = _saved_b2_attempt_observation(runtime_root, invocation_run_id, authorization.ticker)
    ledger = plain_path(Path(runtime_root) / 'saved-b2-journal' / invocation_run_id)
    plan = SavedB2InvocationPlan.model_validate_json(plain_path(ledger / 'plan.json').read_bytes())
    scope = plan.slot(authorization.ticker)
    ordinal = obs.get('attempt', 1)
    intent = json.loads(plain_path(ledger / (digest(authorization.ticker)+(
        f'.attempt-{ordinal}' if plan.maximum_attempts_per_target == 3 else '')+'.intent.json')).read_bytes())
    path = plain_path(Path(runtime_root) / intent['attempt_id'])
    def read(name):
        return json.loads(plain_path(path / name).read_bytes())
    auth, receipt = (read(n) for n in ('production-authorization.json','transport-receipt.json'))
    parent = read('parent-exit.json') if plain_path(path/'parent-exit.json').is_file() else None
    raw_file = plain_path(path / 'raw-output.json')
    if not 0 < raw_file.stat().st_size <= 128*1024:
        raise ValueError('saved_b2_raw_length')
    raw = raw_file.read_bytes()
    proof = receipt.get('transport', {})
    inputs = path / 'approved-input'
    command = proof.get('command')
    raw_hash = sha256_bytes(raw)
    if parent is None:
        completed_bytes = proof.get('raw_bytes') == len(raw) and proof.get('raw_sha256') == raw_hash
    else:
        completed_bytes = (parent.get('child_reaped') is True and parent.get('returncode') == 0
            and parent.get('status') == 'WORKER_EXITED' and parent.get('raw_bytes') == len(raw)
            and parent.get('raw_sha256') == raw_hash)
    if (not completed_bytes or obs.get('worker_group_reaped') is not True
            or (parent is not None and parent.get('execution_integrity', 'CONFIRMED') != 'CONFIRMED')
            or authorization.generation_id != plan.base_generation_id or authorization.source_generation_id != plan.source_generation_id
            or scope['authorization_sha256'] != digest(authorization.model_dump(mode='json'))
            or scope['payload_sha256'] != authorization.request_sha256
            or auth.get('request_id') != path.name or auth.get('contract') != SAVED_B2_CONTRACT
            or auth.get('run_id') != invocation_run_id or auth.get('slot_scope') != scope
            or auth.get('execution_plan_sha256') != plan.sha256 or receipt.get('status') != 'PASS'
            or proof.get('request_id') != path.name or proof.get('model_plan_scope') != scope
            or proof.get('execution_policy') != asdict(SolHighWirePolicy.for_profile(
                profile_from_contract(plan.execution_profile)))
            or proof.get('qualification_sha256') != plan.qualification_sha256
            or not isinstance(command, list) or not command or digest(command[0]) != plan.executable_path_sha256
            or command[1:] != [*command_prefix(profile_from_contract(plan.execution_profile)), '--output-schema',
                               str(inputs/'provider-wire-schema.json'), '-o', str(raw_file), '-']
            or proof.get('cli_returncode') != 0 or proof.get('transport_attempts') != 1
            or proof.get('input_boundary',{}).get('state') != 'DECLARED_INPUT_WITH_DOCUMENTED_RUNTIME_LIMITS'
            or any(proof.get(k) != scope[k] or auth.get(k)!=scope[k]
                   or sha256_bytes(plain_path(inputs / filename).read_bytes()) != scope[k]
                   for k,filename in (('prompt_sha256','prompt.txt'),('schema_sha256','provider-wire-schema.json')))):
        raise ValueError('saved_b2_worker_raw_proof_drift')
    return raw, obs
