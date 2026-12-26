"""One local run ledger over existing OperatorApproval, not a new consent token.

It counts intents before I/O. Source quality, account STOP/Lane and original
Worker/Stage owners remain separate mandatory checks at their original ports.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path

import httpx

from app.services import prospective_class_c_owner as registration
from app.services.unified_snapshot_contract import digest, encoded
from app.services.analysis_topology import (LEGACY, INTEGRATED, BUSINESS, DECISION,
    model_stages, research_stages, business_stage, is_decision)

STATES = ('NO_APPROVAL', 'APPROVED_FROZEN_RUN', 'REGISTRATION_CAPTURED',
          'SOURCE_CAPTURED', 'SOURCE_OWNED', 'MODEL_BUDGETED', 'RENDERED_NO_SEND', 'STOPPED_NO_SEND',
          'QUALITY_STAGE_COMPLETE_NO_SEND')
QUALITY_MODEL_STAGES = ('MARKET', 'CORE', 'A', 'B', 'B2')


def _core_history(state):
    slots = state['timeout_attempts']
    attempts = {slot:[state['used'][key]['attempt'] for key in keys] for slot,keys in slots.items()}
    timeouts = {slot:[state['timed_out'][key] for key in keys if key in state['timed_out']] for slot,keys in slots.items()}
    return attempts,timeouts


def _quality_campaign_binding(origin, *, approval, master_id, children, selected_subjects):
    """Bind historical input provenance to a distinct current model-only run."""
    from app.services.quality_comparison_origin import verify_origin
    from app.services.scoped_monitoring_research import QUALITY_PURPOSE, _quality_subjects
    proof = verify_origin(origin)
    decision = registration._approval(approval)
    market, subjects = proof['market'], list(_quality_subjects(proof, selected_subjects))
    child = children.get(market, {})
    execution = child.get('execution_generation')
    if (market not in ('kr', 'us') or set(children) != {market}
            or subjects != sorted(set(subjects)) or not subjects
            or child.get('generation') != proof['source_generation']
            or not isinstance(execution, str) or not execution
            or execution in (proof['original_run_id'], proof['source_generation'], master_id)
            or master_id in (proof['original_run_id'], proof['source_generation'])
            or child.get('subjects') != subjects or sorted(decision.subjects) != subjects
            or decision.event_id != master_id
            or decision.routine_us_no_send_source_seconds is not None
            or decision.manual_no_send_source_seconds is not None):
        raise ValueError('quality_comparison_fresh_model_only_approval_scope_required')
    return dict(purpose=QUALITY_PURPOSE, origin_sha256=digest(proof), market=market,
        original_run_id=proof['original_run_id'], source_sha256=proof['source_sha256'],
        request_plan_sha256=proof['request_plan_sha256'], original_subjects=list(proof['subjects']),
        selected_subjects=subjects, excluded_subjects=sorted(set(proof['subjects']) - set(subjects)),
        selection_explicit=selected_subjects is not None)


def _quality_prefix_accounting(state, identity, market, stage):
    """Close only a fully accounted current-call prefix, never a render claim."""
    from app.services.model_timeout_retry import dependency_skips
    plan = state['models'].get(market, {})
    if (not identity.get('quality_source') or identity.get('quality_through_stage') != stage
            or stage not in model_stages(identity.get('analysis_topology', LEGACY)) or market != identity['quality_source']['market']
            or state['state'] != 'MODEL_BUDGETED' or state['pending'] or not plan
            or (state.get('runtime') or {}).get('pending')
            or state['http_total'] or state['db_connection_attempts'] or state['retained_models']):
        raise ValueError('quality_comparison_stage_completion_scope')
    order = model_stages(identity.get('analysis_topology', LEGACY))
    prior = set(order[:order.index(stage) + 1])
    prefix = {slot for slot, item_stage in plan['slot_stages'].items() if item_stage in prior}
    retry = plan.get('b2_retry_binding')
    recovery = set((retry or {}).get('core_recovery_slots', {})) & set(state['timeout_attempts'])
    if recovery and not {'CORE', BUSINESS} & prior:
        raise ValueError('quality_comparison_later_stage_call_observed')
    required = prefix | recovery
    calls = {key: call for key, call in state['used'].items()
             if call.get('kind') == 'MODEL' and call.get('market') == market}
    if any(call.get('stage') not in prior or call['slot'] not in required for call in calls.values()):
        raise ValueError('quality_comparison_later_stage_call_observed')
    completed = [call['slot'] for key, call in calls.items() if key in state['completed']]
    omitted, semantic, malformed = (set(state[key]) for key in (
        'timeout_exhausted', 'semantic_rejected', 'format_rejected'))
    if (not (omitted | semantic | malformed) <= required or omitted & semantic
            or (omitted | semantic) & malformed):
        raise ValueError('quality_comparison_stage_omission_scope')
    skipped = dependency_skips(retry, omitted, state['core_completed'], state['subject_partitions']) & prefix
    if (len(completed) != len(set(completed))
            or set(completed) != required - omitted - semantic - malformed - skipped):
        raise ValueError('quality_comparison_stage_prefix_incomplete')
    cap = identity.get('quality_first_attempt_cap')
    if cap is not None and (state['model_total'] != cap or len(completed) != cap
            or recovery or omitted or semantic or malformed or skipped):
        raise ValueError('quality_comparison_bounded_prefix_not_fully_accepted')
    return dict(through_stage=stage, required_slots=sorted(required), accepted_slots=sorted(completed),
        timeout_slots=sorted(omitted), semantic_slots=sorted(semantic), format_slots=sorted(malformed),
        dependency_skipped_slots=sorted(skipped), partition_slots=sorted(state['subject_partitions']),
        model_invocations=state['model_total'], financial_http_invocations=0, database_connections=0)


class SelectedRunLedger:
    def __init__(self, *, path, approval, master_id, children, provider_caps,
                 max_http, max_models, database_identity, onboarding=False, database_budget=None,
                 wallclock_seconds_max=None, runtime_cap=None, onboarding_subjects=None,
                 staged_markets=False, capture_max_private_export_bytes=None, timeout_retry_cap=0, b2_retry_policy=None,
                 timeout_retry_market='us', plan_http_market=None, core_timeout_retry_mode=None,
                 exact_research_owner=None, retained_origin=None, quality_origin=None,
                 quality_selected_subjects=None, quality_through_stage=None, analysis_topology=LEGACY,
                 execution_profile=None, quality_resume=None, quality_first_attempt_cap=None):
        model_stages(analysis_topology)
        decision = registration._approval(approval)
        from app.services.unified_stock_acquisition import UNIVERSE
        from app.services.model_timeout_retry import ALL_STAGE_POLICIES, ALL_MODEL_STAGE_TWO_RETRY_V2, roster_model_ceiling
        from app.services.model_execution_plan import CORE_SINGLETON_RETRY, CORE_SINGLETON_RETRY_V2
        dynamic_retry = b2_retry_policy in ALL_STAGE_POLICIES
        current_single_market = (dynamic_retry and staged_markets is True and not onboarding
            and timeout_retry_cap == 0 and set(children) == {timeout_retry_market}
            and timeout_retry_market in ('us','kr'))
        single_us = (staged_markets is True and set(children) == {'us'}
                     and tuple(children['us']['subjects']) == UNIVERSE['us'])
        if (not master_id or not (current_single_market or not dynamic_retry and (set(children) == {'us', 'kr'} or single_us))
                or core_timeout_retry_mode is not None and (not current_single_market
                    or core_timeout_retry_mode != (CORE_SINGLETON_RETRY_V2
                        if b2_retry_policy == ALL_MODEL_STAGE_TWO_RETRY_V2 else CORE_SINGLETON_RETRY))
                or len({c['generation'] for c in children.values()}) != len(children)
                or any(c['generation'] == master_id for c in children.values())
                or any(not c['subjects'] or len(set(c['subjects'])) != len(c['subjects']) for c in children.values())
                or sorted(t for c in children.values() for t in c['subjects']) != sorted(decision.subjects)
                or any(type(n) is not int or n < 0 for n in (*provider_caps.values(), max_http, max_models))
                or (runtime_cap is None and sum(provider_caps.values()) > max_http)):
            raise ValueError('selected_frozen_run_scope_invalid')
        self.approval = approval
        self.path = Path(path)
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise ValueError('selected_run_ledger_symlink')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.identity = dict(contract='selected-run-budget-ledger-v1', master_id=master_id,
            approval_event=decision.event_id, approval_sha256=digest(decision.model_dump(mode='json')),
            authorized_at=decision.effective_at.isoformat(), expires_at=decision.expires_at.isoformat(),
            children=deepcopy(children), provider_caps=dict(provider_caps), max_http=max_http,
            max_models=max_models, database_identity=database_identity, retry=0, send=False)
        if execution_profile is not None:
            from app.services.analysis_execution_policy import runtime_policy_for_profile
            from app.services.vnext_execution_profile import SOL_62_HIGH_V1
            runtime = runtime_policy_for_profile(execution_profile)
            if not current_single_market:
                raise ValueError('selected_explicit_execution_single_market_required')
            if runtime.execution_profile == SOL_62_HIGH_V1.contract:
                self.identity['runtime_policy'] = runtime.to_dict()
        if analysis_topology == INTEGRATED:
            if not current_single_market or retained_origin is not None:
                raise ValueError('integrated_new_single_market_execution_required')
            self.identity['analysis_topology'] = INTEGRATED
        if retained_origin is not None:
            from app.services.retained_regular_resume import retained_campaign_binding
            if (not current_single_market or exact_research_owner is not None or quality_origin is not None
                    or database_identity is not None
                    or provider_caps or max_http or plan_http_market is not None or onboarding
                    or capture_max_private_export_bytes is not None):
                raise ValueError('retained_resume_model_only_campaign_required')
            self.identity['retained_source'] = retained_campaign_binding(retained_origin, approval=approval,
                master_id=master_id, children=children)
        if quality_origin is not None:
            if (not current_single_market or exact_research_owner is not None or retained_origin is not None
                    or database_identity is not None or database_budget is not None
                    or provider_caps or max_http or plan_http_market is not None or onboarding
                    or capture_max_private_export_bytes is not None):
                raise ValueError('quality_comparison_model_only_campaign_required')
            self.identity['quality_source'] = _quality_campaign_binding(quality_origin, approval=approval,
                master_id=master_id, children=children, selected_subjects=quality_selected_subjects)
            if quality_through_stage is not None:
                if quality_through_stage not in model_stages(analysis_topology):
                    raise ValueError('quality_comparison_known_stage_required')
                self.identity['quality_through_stage'] = quality_through_stage
        elif quality_selected_subjects is not None:
            raise ValueError('quality_comparison_origin_required_for_subject_subset')
        elif quality_through_stage is not None:
            raise ValueError('quality_comparison_origin_required_for_stage_prefix')
        if quality_first_attempt_cap is not None:
            if (not self.identity.get('quality_source') or quality_through_stage is None
                    or quality_resume is not None or type(quality_first_attempt_cap) is not int
                    or not 0 < quality_first_attempt_cap <= max_models):
                raise ValueError('quality_comparison_bounded_stage_required')
            self.identity['quality_first_attempt_cap'] = quality_first_attempt_cap
        if quality_resume is not None:
            from app.services.quality_comparison_resume import ResumeOrigin, prefix_stages
            if (type(quality_resume) is not ResumeOrigin or not self.identity.get('quality_source')
                    or analysis_topology != INTEGRATED or quality_through_stage is not None):
                raise ValueError('qc_resume_requires_integrated_full')
            resume = quality_resume.verify()
            if (resume['original_origin_sha256'] != self.identity['quality_source']['origin_sha256']
                    or resume['selected_subjects'] != self.identity['quality_source']['selected_subjects']
                    or resume['source_generation'] != children[timeout_retry_market]['generation']
                    or any(c.get('execution_generation') == resume['parent_run_id'] for c in children.values())):
                raise ValueError('qc_resume_origin_scope_changed')
            prefix_stages(resume['restart_stage'])
            self.identity['quality_resume'] = resume
        if core_timeout_retry_mode is not None:
            self.identity['core_timeout_retry_mode'] = core_timeout_retry_mode
        if exact_research_owner is not None:
            from app.services.exact_research_admission import PURPOSE, data
            _, receipt = data(exact_research_owner)
            scope = receipt['scope']
            market = receipt['market']
            if (not current_single_market or database_identity is not None or capture_max_private_export_bytes is not None
                    or plan_http_market != market or receipt['approval_sha256'] != self.identity['approval_sha256']
                    or children[market]['generation'] != receipt['generation_id']
                    or set(children[market]['subjects']) != set(receipt['bindings'])):
                raise ValueError('exact_research_campaign_scope_mismatch')
            self.identity.update(purpose=PURPOSE, source_admission_sha256=digest(receipt),
                exact_research_limits={'max_http': scope['max_http'], 'providers': scope['provider_caps'],
                    'identity_http': receipt['official_receipt'].get('identity_http', {})})
        if plan_http_market is not None:
            if (plan_http_market not in children or onboarding or max_http or provider_caps
                    or runtime_cap is None or not staged_markets):
                raise ValueError('selected_plan_http_open_requires_unbound_regular_market')
            self.identity['plan_http_market'] = plan_http_market
        if decision.routine_us_no_send_source_seconds is not None:
            if set(children) != {'us'} or onboarding or wallclock_seconds_max is None:
                raise ValueError('selected_routine_us_no_send_source_scope')
            self.identity['routine_us_no_send_source_seconds'] = decision.routine_us_no_send_source_seconds
        if type(staged_markets) is not bool or (staged_markets and runtime_cap is None):
            raise ValueError('selected_staged_runtime_cap_required')
        if staged_markets:
            self.identity['staged_markets'] = True
        if (type(timeout_retry_cap) is not int or timeout_retry_cap not in (0,1,2)
                or timeout_retry_cap and (not staged_markets or onboarding
                    or wallclock_seconds_max is None)):
            raise ValueError('selected_timeout_retry_requires_finite_research_only_run')
        if timeout_retry_market not in ('us','kr') or timeout_retry_market=='kr' and (
                timeout_retry_cap not in (0,1) or not (timeout_retry_cap or b2_retry_policy) or onboarding
                or not dynamic_retry and tuple(children.get('kr',{}).get('subjects',())) != UNIVERSE['kr']):
            raise ValueError('selected_kr_market_retry_scope')
        if timeout_retry_market=='kr':
            self.identity['timeout_retry_market']='kr'
        if timeout_retry_cap:
            self.identity['timeout_retry_cap'] = timeout_retry_cap
            if max_http or plan_http_market:
                if not plan_http_market and not any(provider_caps.values()):
                    raise ValueError('selected_fresh_timeout_retry_provider_caps_required')
                self.identity['fresh_timeout_retry_market'] = timeout_retry_market
        if b2_retry_policy is not None:
            from app.services.model_timeout_retry import retry_policy_limits, B2_PER_TICKER_ONE_RETRY_V1, FULL_RETRY_POLICIES
            _,retry_reserves,retry_maximum = retry_policy_limits(b2_retry_policy)
            if (timeout_retry_cap not in (0,1)
                    or timeout_retry_cap and b2_retry_policy!=B2_PER_TICKER_ONE_RETRY_V1
                    or not staged_markets or onboarding
                    or (timeout_retry_market=='us' and set(children) != {'us'})
                    or wallclock_seconds_max is None
                    or b2_retry_policy not in FULL_RETRY_POLICIES and max_models != retry_maximum
                    or dynamic_retry and max_models != roster_model_ceiling(children[timeout_retry_market]['subjects'],
                        core_timeout_retry_mode=core_timeout_retry_mode, retry_policy=b2_retry_policy,
                        topology=analysis_topology, execution_profile=execution_profile)):
                raise ValueError('selected_b2_retry_new_us_campaign_required')
            self.identity['b2_retry_policy'] = b2_retry_policy
            if max_http or plan_http_market:
                if not plan_http_market and not any(provider_caps.values()):
                    raise ValueError('selected_fresh_timeout_retry_provider_caps_required')
                self.identity['fresh_timeout_retry_market'] = timeout_retry_market
        if capture_max_private_export_bytes is not None:
            from app.services.minimal_class_c_export import validate_export_limit
            self.identity['capture_max_private_export_bytes'] = validate_export_limit(capture_max_private_export_bytes)
        if onboarding:
            from app.services.vnext_execution_profile import SOL_HIGH_V1
            selected = {m:list(c['subjects']) for m,c in children.items()} if onboarding_subjects is None else onboarding_subjects
            if (set(selected) != set(children) or any(len(set(ts)) != len(ts)
                    or not set(ts) <= set(children[m]['subjects']) for m,ts in selected.items())):
                raise ValueError('selected_onboarding_subject_subset_required')
            slots = {m: {t: ['CORE', 'DECISION'] for t in ts} for m,ts in selected.items()}
            maximum = 2 * sum(len(ts) for ts in selected.values())
            if maximum > max_models:
                raise ValueError('selected_onboarding_model_reserve_exceeds_cap')
            self.identity['onboarding'] = dict(slots=slots, max_models=maximum,
                profile=SOL_HIGH_V1.contract, model=SOL_HIGH_V1.model, effort=SOL_HIGH_V1.effort)
        elif onboarding_subjects is not None:
            raise ValueError('selected_onboarding_configuration_required')
        if database_budget is not None:
            if (not onboarding or not database_budget or (runtime_cap is None and sum(provider_caps.values()) != max_http) or any(
                    type(n) is not int or n < 0 for n in database_budget.values())):
                raise ValueError('selected_finite_database_budget_required')
            self.identity['database_budget'] = dict(database_budget)
        if wallclock_seconds_max is not None:
            if type(wallclock_seconds_max) is not int or not 1 <= wallclock_seconds_max <= 86400:
                raise ValueError('selected_finite_wallclock_max_required')
            self.identity['wallclock_seconds_max'] = wallclock_seconds_max
        if runtime_cap is not None:
            maximum = 14
            if dynamic_retry:
                maximum = roster_model_ceiling(children[timeout_retry_market]['subjects'],
                    core_timeout_retry_mode=core_timeout_retry_mode, retry_policy=b2_retry_policy,
                    topology=analysis_topology, execution_profile=execution_profile)
            elif staged_markets:
                from app.services.unified_stock_acquisition import UNIVERSE
                if any(not set(c['subjects']) <= set(UNIVERSE[m]) for m,c in children.items()):
                    raise ValueError('selected_staged_original_roster_required')
                monitoring = sum(1+3*((len(c['subjects'])+2)//3)+len(c['subjects']) for c in children.values())
                maximum = min(88, monitoring+self.identity.get('onboarding',{}).get('max_models',0)) + (retry_reserves if b2_retry_policy else timeout_retry_cap)
            if not runtime_cap.get('endpoints') or max_models>maximum:
                raise ValueError('runtime_cap_endpoints_and_fourteen_model_max_required')
            self.identity['runtime_cap'] = deepcopy(runtime_cap)
        self._event('OPEN')
        if exact_research_owner is not None:
            self._event('EXACT_RESEARCH_ADMITTED', market=market, receipt=receipt)
        registration.bind_run_stop(approval,self.stop)

    def _external(self):
        now = datetime.now(timezone.utc)
        maximum = self.identity.get('wallclock_seconds_max')
        if maximum is not None and now >= datetime.fromisoformat(self.identity['authorized_at'])+timedelta(seconds=maximum):
            raise ValueError('selected_campaign_wallclock_exhausted')
        if self.approval is None:
            if not datetime.fromisoformat(self.identity['authorized_at'])<=now<datetime.fromisoformat(self.identity['expires_at']):
                raise ValueError('selected_worker_frozen_approval_expired')
            return
        decision = registration._approval(self.approval)
        if digest(decision.model_dump(mode='json')) != self.identity['approval_sha256']:
            raise ValueError('selected_run_approval_changed')

    def worker_binding(self):
        self._external()
        if self.state()['state']=='STOPPED_NO_SEND':raise ValueError('selected_run_stopped')
        return dict(path=str(self.path.absolute()),identity_sha256=digest(self.identity))

    @classmethod
    def attach_worker(cls, binding):
        """Existing trusted worker frame pins this budget file; no new token.

        Backend revoke appends STOP to this same locked file before completing.
        The worker cannot issue approvals, refreeze plans or refill counters.
        """
        path=Path(binding['path'])
        if not path.is_absolute() or any(p.is_symlink() for p in (path,*path.parents)) or not path.is_file():
            raise ValueError('selected_worker_existing_budget_required')
        with path.open('rb') as f:first=json.loads(f.readline())
        if digest(first['identity'])!=binding['identity_sha256']:
            raise ValueError('selected_worker_budget_identity_changed')
        instance=object.__new__(cls)
        instance.path,instance.identity,instance.approval=path,first['identity'],None
        instance._external()
        instance._event('OPEN')
        return instance

    def _event(self, event, **value):
        with os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), 'r+b') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            raw = f.read()
            if raw and not raw.endswith(b'\n'):
                raise ValueError('selected_run_torn_intent_no_replay')
            state = dict(state='APPROVED_FROZEN_RUN', registration=None, registration_receipt=None, db_intent=False,
                db_connection_attempts=0, preopen_corrections=0, reserved_connection_unentered=False,
                reserved_connection_continued=False,
                plans={}, sources={}, captures=[], models={}, used={}, pending=None, completed=[],
                http={}, http_total=0, source_http_total=0, model_total=0, db_select_reserved=0, db_select_actual=0,
                onboarding_http_plans={}, onboarding_model_total=0, monitoring_model_total=0,
                onboarding_accepted={}, onboarding_failed={}, database_used={}, wire_fingerprints=[],runtime=None)
            state.update(active_markets=list(self.identity['children']), registrations={},
                registration_pending=False, registration_markets=[], selected_subjects={}, rendered_markets={}, failed_markets={},
                registration_revalidations={}, timeout_attempts={}, timed_out={}, timeout_exhausted=[],
                deferred_not_attempted={}, not_attempted={},
                semantic_rejected={}, format_rejected={}, retry_used=0, core_completed={}, core_scopes={},
                model_outputs={}, research_source_admission=None, research_source_cutoff=None)
            state.update(subject_partitions={}, retained_models={}, retained_source=None)
            if self.identity.get('quality_source'):
                state['quality_source'] = None
            previous, count = None, 0
            for line in raw.splitlines():
                row = json.loads(line)
                pin = row.pop('sha256')
                if (row['identity'] != self.identity or row['previous'] != previous
                        or row['sequence'] != count or digest(row) != pin):
                    raise ValueError('selected_run_ledger_identity_or_chain_drift')
                self._apply(state, row['event'], row['value'])
                previous, count = pin, count + 1
            if event != 'OPEN' or not raw:
                self._apply(state, event, value)
                row = dict(identity=self.identity, sequence=count, previous=previous, event=event, value=value,
                    recorded_at=datetime.now(timezone.utc).isoformat())
                row['sha256'] = digest(row)
                content = encoded(row) + b'\n'
                from app.services.research_artifact_budget import active_budget
                if (budget := active_budget()) is not None:
                    budget.before_write(self.path, len(content), role='result')
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            return state

    def _apply(self, s, event, v):
        children = self.identity['children']
        staged = self.identity.get('staged_markets', False)
        required = set(s['active_markets']) if staged else set(children)
        if event == 'OPEN': return
        if self.identity.get('quality_source') and (
                event.startswith(('REGISTRATION', 'DB_', 'PHYSICAL_', 'ONBOARDING'))
                or event in {'REGISTERED_SUBJECTS', 'PREOPEN_CORRECTION', 'PLAN', 'CAPTURE', 'SOURCE',
                             'EXACT_RESEARCH_ADMITTED', 'RETAINED_SOURCE_ADMITTED',
                             'MODEL_INHERIT_MARKET'}
                or event == 'MODEL_RETAINED' and not self.identity.get('quality_resume')
                or event == 'INTENT' and v.get('kind') != 'MODEL'):
            raise ValueError('quality_comparison_has_no_financial_or_database_authority')
        through = self.identity.get('quality_through_stage')
        if through is not None and event == 'INTENT' and v.get('kind') == 'MODEL':
            order = model_stages(self.identity.get('analysis_topology', LEGACY))
            if v.get('stage') not in order[:order.index(through) + 1]:
                raise ValueError('quality_comparison_later_stage_call_not_authorized')
            cap = self.identity.get('quality_first_attempt_cap')
            if cap is not None and (s['model_total'] >= cap
                    or (v.get('attempt') or {}).get('ordinal') != 1
                    or v.get('slot') not in s['models'].get(v.get('market'), {}).get('slot_ids', ())):
                raise ValueError('quality_comparison_first_attempt_cap_or_retry_forbidden')
        if through is not None and event in ('RENDER', 'RENDER_MARKET'):
            raise ValueError('quality_comparison_stage_prefix_is_not_render_completion')
        if self.identity.get('retained_source') and (
                event.startswith(('REGISTRATION', 'DB_', 'PHYSICAL_', 'ONBOARDING'))
                or event in {'REGISTERED_SUBJECTS', 'PREOPEN_CORRECTION', 'PLAN', 'CAPTURE', 'SOURCE', 'EXACT_RESEARCH_ADMITTED'}
                or event == 'INTENT' and v.get('kind') != 'MODEL'):
            raise ValueError('retained_resume_has_no_financial_or_database_authority')
        if self.identity.get('source_admission_sha256') and (
                event.startswith('REGISTRATION') or event.startswith('DB_')
                or event in {'REGISTERED_SUBJECTS','PREOPEN_CORRECTION'}):
            raise ValueError('exact_research_campaign_has_no_database_or_registration_authority')
        if event == 'EXACT_RESEARCH_ADMITTED':
            market = v['market']
            receipt = v['receipt']
            if (s['research_source_admission'] is not None or s['state'] != 'APPROVED_FROZEN_RUN'
                    or self.identity.get('source_admission_sha256') != digest(receipt)
                    or market not in required or receipt['market'] != market
                    or set(receipt['bindings']) != set(children[market]['subjects'])):
                raise ValueError('exact_research_ledger_source_admission_changed')
            s['research_source_admission'] = digest(receipt)
            s['research_source_cutoff'] = receipt['cutoff']
            s['selected_subjects'][market] = list(children[market]['subjects'])
            return
        if self.identity.get('plan_http_market') and event in ('PLAN', 'INTENT', 'RESULT'):
            from app.services.campaign_runtime_cap import runtime_state, apply_plan_http_event
            if s['runtime'] is None:
                s['runtime'] = runtime_state()
            apply_plan_http_event(s['runtime'], event, v, self.identity)
        if event.startswith('PHYSICAL_'):
            from app.services.campaign_runtime_cap import runtime_state,apply_runtime_event
            if not self.identity.get('runtime_cap'):
                raise ValueError('runtime_cap_not_enabled')
            if s['runtime'] is None:s['runtime']=runtime_state()
            if event == 'PHYSICAL_INTENT' and v.get('optional_news'):
                pending = s['used'].get(s['pending'], {})
                if (v['optional_news']['plan_sha256'] != s['plans'].get(v['market'])
                        or pending.get('key') != 'HTTP:us:' + v['optional_news']['logical_id']
                        or pending.get('provider') != v['provider']):
                    raise ValueError('selected_optional_news_pending_plan_mismatch')
            if event == 'PHYSICAL_INTENT' and v.get('optional_night'):
                pending = s['used'].get(s['pending'], {})
                if (v['optional_night']['plan_sha256'] != s['plans'].get(v['market'])
                        or pending.get('key') != 'HTTP:us:' + v['optional_night']['logical_id']
                        or pending.get('provider') != v['provider']):
                    raise ValueError('selected_optional_night_pending_plan_mismatch')
            apply_runtime_event(s['runtime'],event,v,self.identity)
            s['http_total']=s['runtime']['total']
            s['http']=dict(s['runtime']['providers'])
            return
        if event == 'DB_AUDIT':
            if (not s['db_connection_attempts'] or v['connections'] != s['db_connection_attempts']
                    or not 0 <= v['completed'] <= v['attempted'] <= s['db_select_reserved']):
                raise ValueError('selected_database_usage_audit_gap')
            s['db_select_actual'] = v['attempted']
            return
        if event == 'STOP':
            # Final revocation removes the current model-only capability; it
            # does not turn a completed isolated comparison into a failure.
            # All other STOP causes and ordinary production ledgers retain
            # their original behavior.
            if (self.identity.get('quality_source') and v.get('reason') == 'ORIGINAL_BACKEND_AUTHORITY_REVOKED'
                    and s['state'] in ('RENDERED_NO_SEND', 'QUALITY_STAGE_COMPLETE_NO_SEND')
                    and not s['pending']):
                s['quality_approval_revoked'] = True
                return
            s['state'] = 'STOPPED_NO_SEND'
            return
        if event == 'PREOPEN_CORRECTION':
            if (s['state'] != 'STOPPED_NO_SEND' or not s['db_intent'] or s['registration'] is not None
                    or s['db_connection_attempts'] > int(v.get('reserved_argument_failure') is True) or s['preopen_corrections']
                    or v['observed_connections'] != 0 or v['observed_selects'] != 0):
                raise ValueError('selected_cannot_repair_consumed_database_attempt')
            # No counter or intent is cleared. A local Python argument error
            # before connect is not a second physical database attempt.
            s.update(state='APPROVED_FROZEN_RUN', preopen_corrections=1,
                reserved_connection_unentered=bool(s['db_connection_attempts']))
            return
        if s['state'] in ('STOPPED_NO_SEND', 'RENDERED_NO_SEND', 'QUALITY_STAGE_COMPLETE_NO_SEND'):
            raise ValueError('selected_run_terminal_no_new_work')
        if event == 'QUALITY_SOURCE_ADMITTED':
            origin = self.identity.get('quality_source')
            market, receipt = v['market'], v['receipt']
            selection = receipt.get('quality_source_selection', {})
            if (not origin or s['state'] != 'APPROVED_FROZEN_RUN' or s['quality_source'] is not None
                    or s['pending'] or s['used'] or s['db_intent'] or s['http_total']
                    or market != origin['market'] or receipt.get('quality_origin_sha256') != origin['origin_sha256']
                    or receipt.get('quality_approval_sha256') != self.identity['approval_sha256']
                    or receipt.get('purpose') != origin['purpose']
                    or any(selection.get(key) != origin[key] for key in (
                        'original_subjects', 'selected_subjects', 'excluded_subjects', 'selection_explicit'))
                    or selection.get('original_source_sha256') != origin['source_sha256']
                    or not isinstance(selection.get('source_projection_sha256'), str)
                    or len(selection['source_projection_sha256']) != 64
                    or receipt['generation_id'] != children[market]['execution_generation']
                    or receipt['source_generation_id'] != children[market]['generation']
                    or receipt['subjects'] != children[market]['subjects']
                    or receipt['request_plan_sha256'] != origin['request_plan_sha256']):
                raise ValueError('quality_comparison_source_admission_changed')
            s['quality_source'] = digest(receipt)
            s['sources'][market] = digest(receipt)
            s['plans'][market] = receipt['request_plan_sha256']
            s['selected_subjects'][market] = list(receipt['subjects'])
            s['state'] = 'SOURCE_OWNED'
        elif event == 'RETAINED_SOURCE_ADMITTED':
            origin = self.identity.get('retained_source')
            market, receipt = v['market'], v['receipt']
            if (not origin or s['state'] != 'APPROVED_FROZEN_RUN' or s['retained_source'] is not None
                    or s['pending'] or s['used'] or s['db_intent'] or s['http_total']
                    or market != origin['market'] or receipt['retained_origin_sha256'] != origin['origin_sha256']
                    or receipt['generation_id'] != children[market]['execution_generation']
                    or receipt['source_generation_id'] != children[market]['generation']
                    or receipt['subjects'] != children[market]['subjects']
                    or receipt['request_plan_sha256'] != origin['request_plan_sha256']):
                raise ValueError('retained_resume_source_admission_changed')
            s['retained_source'] = digest(receipt)
            s['sources'][market] = digest(receipt)
            s['plans'][market] = receipt['request_plan_sha256']
            s['selected_subjects'][market] = list(receipt['subjects'])
            s['state'] = 'SOURCE_OWNED'
        elif event == 'ONBOARDING_HTTP_PLAN':
            m = v['market']
            if (not self.identity.get('onboarding') or m not in children
                    or m in s['onboarding_http_plans'] or s['http_total']
                    or not v['logical_ids'] or len(set(v['logical_ids'])) != len(v['logical_ids'])):
                raise ValueError('selected_onboarding_http_plan_not_frozen')
            s['onboarding_http_plans'][m] = v
        elif event == 'ONBOARDING_DB':
            operation = v['operation']
            maximum = self.identity.get('database_budget', {}).get(operation, 0)
            used = s['database_used'].get(operation, 0)
            if type(v['units']) is not int or v['units'] < 1 or used+v['units'] > maximum:
                raise ValueError('selected_database_operation_budget_exhausted')
            s['database_used'][operation] = used+v['units']
        elif event == 'ONBOARDING_INTENT':
            config = self.identity.get('onboarding', {})
            m, ticker, stage, key = (v[k] for k in ('market', 'ticker', 'stage', 'key'))
            subject = m+':'+ticker
            slots = config.get('slots', {}).get(m, {}).get(ticker, ())
            if (s['pending'] or key in s['used'] or stage not in slots
                    or subject in s['onboarding_failed']
                    or s['state'] not in ('APPROVED_FROZEN_RUN', 'REGISTRATION_CAPTURED')
                    or s['onboarding_model_total'] >= config.get('max_models', 0)
                    or s['model_total'] >= self.identity['max_models']
                    or (stage == 'DECISION' and 'CORE' not in s['onboarding_accepted'].get(subject, {}))):
                raise ValueError('selected_onboarding_duplicate_dependency_or_budget')
            s['model_total'] += 1
            s['onboarding_model_total'] += 1
            s['used'][key] = v
            s['pending'] = key
        elif event == 'ONBOARDING_RESULT':
            key = v['key']
            call = s['used'].get(key, {})
            if s['pending'] != key or not key.startswith('ONBOARDING:'):
                raise ValueError('selected_onboarding_result_without_intent')
            s['pending'] = None
            s['completed'].append(key)
            subject = call['market']+':'+call['ticker']
            if v['ok']:
                s['onboarding_accepted'].setdefault(subject, {})[call['stage']] = v['output_sha256']
            else:
                # Validation failure is subject-local; consumed slots never refill.
                s['onboarding_failed'][subject] = v
        elif event == 'ONBOARDING_SUBJECT_FAILED':
            m, ticker = v['market'], v['ticker']
            if (not self.identity.get('onboarding') or m not in children
                    or ticker not in children[m]['subjects'] or s['pending']):
                raise ValueError('selected_onboarding_failure_scope_invalid')
            s['onboarding_failed'][m+':'+ticker] = v
        elif event == 'DB_INTENT':
            markets = v.get('markets', list(children))
            if (market := self.identity.get('fresh_timeout_retry_market')) and markets != [market]:
                raise ValueError('selected_fresh_timeout_retry_market_scope')
            if staged:
                if (len(markets)!=1 or not set(markets)<=set(children) or s['registration_pending'] or s['pending']
                        or any(m in s['registrations'] for m in markets)
                        or any(m not in s['rendered_markets'] and m not in s['failed_markets'] for m in s['registrations'])):
                    raise ValueError('selected_registration_already_attempted')
                s.update(active_markets=list(markets), registration_markets=list(markets),
                    registration_pending=True, db_intent=True, registration=None, registration_receipt=None,
                    db_select_reserved=s['db_select_reserved']+5, state='APPROVED_FROZEN_RUN')
            else:
                if s['db_intent']: raise ValueError('selected_registration_already_attempted')
                s.update(db_intent=True, db_select_reserved=5)
        elif event == 'DB_REVALIDATE':
            m=v['market']
            if (self.identity.get('fresh_timeout_retry_market') or not staged
                    or m not in s['failed_markets'] or m not in s['registrations']
                    or m in s['registration_revalidations'] or m in s['sources'] or m in s['models']
                    or s['registration_pending'] or s['pending']
                    or v['previous_capture_sha256']!=s['registrations'][m]['sha256']
                    or not isinstance(v['requested_work_order_sha256'],str)
                    or len(v['requested_work_order_sha256'])!=64):
                raise ValueError('selected_explicit_single_registration_revalidation_required')
            s['registration_revalidations'][m]=dict(previous=s['registrations'][m],**v)
            s.update(active_markets=[m],registration_markets=[m],registration_pending=True,
                db_intent=True,registration=None,registration_receipt=None,
                db_select_reserved=s['db_select_reserved']+5,state='APPROVED_FROZEN_RUN')
        elif event == 'DB_OPEN':
            if (not s['db_intent'] or s['registration'] is not None or
                    (s['db_connection_attempts'] >= len(s['registrations'])+1+len(s['registration_revalidations'])
                     if staged else s['db_connection_attempts'])):
                raise ValueError('selected_database_connection_already_attempted')
            s['db_connection_attempts'] += 1
        elif event == 'DB_OPEN_RESERVED_CONTINUATION':
            if (s['state']!='APPROVED_FROZEN_RUN' or not s['reserved_connection_unentered']
                    or s['reserved_connection_continued'] or s['registration'] is not None
                    or s['db_connection_attempts']!=1):
                raise ValueError('selected_reserved_connection_not_available')
            s['reserved_connection_continued']=True
        elif event == 'REGISTRATION':
            if not s['db_intent'] or s['registration'] is not None or not 1 <= v['selects'] <= 5:
                raise ValueError('selected_registration_receipt_gap')
            if digest(v['receipt']) != v['sha256']:
                raise ValueError('selected_registration_receipt_hash_drift')
            s.update(registration=v['sha256'], registration_receipt=v['receipt'],
                db_select_actual=s['db_select_actual']+v['selects'] if staged else v['selects'], state='REGISTRATION_CAPTURED')
            if staged:
                for market in s['registration_markets']:
                    s['registrations'][market] = dict(sha256=v['sha256'],receipt=v['receipt'])
                s['registration_pending'] = False
        elif event == 'REGISTERED_SUBJECTS':
            market, subjects = v['market'], v['subjects']
            if (not staged or market not in required or market not in s['registrations']
                    or market in s['selected_subjects'] or not subjects or len(set(subjects))!=len(subjects)
                    or not set(subjects)<=set(children[market]['subjects'])
                    or v['capture_sha256']!=s['registrations'][market]['sha256']):
                raise ValueError('selected_current_registered_subset_required')
            s['selected_subjects'][market] = list(subjects)
        elif event == 'PLAN':
            m = v['market']
            if (s['registration'] is None and s['research_source_admission'] is None or m not in required or m in s['plans']
                    or (staged and m not in s['selected_subjects']) or (not staged and s['source_http_total'])):
                raise ValueError('selected_plan_must_freeze_once_before_http')
            s['plans'][m] = v['sha256']
        elif event == 'CAPTURE':
            m = v['market']
            if (not required<=set(s['plans']) or m not in required or m in s['captures'] or s['pending']
                    or (self.identity.get('fresh_timeout_retry_market') and (s['runtime'] or {}).get('pending'))):
                raise ValueError('selected_source_capture_gap')
            s['captures'].append(m)
            if required<=set(s['captures']): s['state'] = 'SOURCE_CAPTURED'
        elif event == 'SOURCE':
            m = v['market']
            if m not in s['captures'] or m in s['sources']:
                raise ValueError('selected_source_admission_gap')
            s['sources'][m] = v['sha256']
            if required<=set(s['sources']): s['state'] = 'SOURCE_OWNED'
        elif event == 'MODEL_PLAN':
            m = v['market']
            if (not required<=set(s['sources']) or m not in required or m in s['models']
                    or (not staged and s['monitoring_model_total'])):
                raise ValueError('selected_model_source_or_freeze_gap')
            retry_market = self.identity.get('timeout_retry_market','us')
            if (self.identity.get('timeout_retry_cap') and not self.identity.get('b2_retry_policy')
                    and retry_market=='kr' and self.identity['max_models']<v['slots']+self.identity['timeout_retry_cap']):
                raise ValueError('KR_MARKET_RETRY_BUDGET_APPROVAL_REQUIRED')
            if self.identity.get('timeout_retry_cap') and not self.identity.get('b2_retry_policy') and (m!=retry_market or v.get('inherited_market_slot')
                    or v['slots']+self.identity['timeout_retry_cap'] != self.identity['max_models']
                    or set(v.get('slot_stages',{})) != set(v['slot_ids'])
                    or retry_market=='kr' and list(v['slot_stages'].values()).count('MARKET')!=1):
                raise ValueError('selected_model_retry_plan_scope')
            if self.identity.get('b2_retry_policy'):
                from app.services.model_timeout_retry import validate_b2_retry_binding, b2_retry_budget_bounds, all_stage_retry
                retry = validate_b2_retry_binding(v['b2_retry_binding'])
                if self.identity.get('runtime_policy'):
                    from app.services.analysis_execution_policy import validate_runtime_policy
                    validate_runtime_policy(self.identity['runtime_policy'], retry.get('execution_profile'))
                minimum, maximum = b2_retry_budget_bounds(retry,
                    retry_cap=self.identity.get('timeout_retry_cap',0), retry_market=retry_market)
                if self.identity['max_models']<minimum:
                    raise ValueError('MODEL_RETRY_BUDGET_APPROVAL_REQUIRED:required='+str(minimum))
                if (m != retry_market or retry['policy'] != self.identity['b2_retry_policy'] or v.get('inherited_market_slot') or retry['plan_sha256'] != v['sha256']
                        or retry.get('core_timeout_retry_mode') != self.identity.get('core_timeout_retry_mode')
                        or v['slots'] != retry['base_slots'] or not all_stage_retry(retry) and self.identity['max_models'] > maximum
                        or v['slot_stages'] != retry['slot_stages'] or set(v['slot_ids']) != set(retry['slot_stages'])):
                    raise ValueError('selected_model_per_ticker_plan_scope')
            cap = self.identity.get('quality_first_attempt_cap')
            if cap is not None:
                order = model_stages(self.identity.get('analysis_topology', LEGACY))
                prefix = order[:order.index(self.identity['quality_through_stage']) + 1]
                if sum(stage in prefix for stage in v.get('slot_stages', {}).values()) != cap:
                    raise ValueError('quality_comparison_first_attempt_count_mismatch')
            s['models'][m] = v
            if (sum(r['slots'] for r in s['models'].values()) + self.identity.get('onboarding', {}).get('max_models', 0)
                    + (0 if self.identity.get('b2_retry_policy') else self.identity.get('timeout_retry_cap', 0))
                    > self.identity['max_models']):
                raise ValueError('selected_model_plan_over_cap')
            if required<=set(s['models']): s['state'] = 'MODEL_BUDGETED'
        elif event == 'MODEL_INHERIT_MARKET':
            m = v['market']
            plan = s['models'].get(m, {})
            if (m != 'kr' or s['state'] != 'MODEL_BUDGETED' or s['pending'] or v['plan'] != plan.get('sha256')
                    or not plan.get('inherited_market_slot') or v['slot'] != plan['inherited_market_slot']
                    or plan.get('market_lineage') is not None or v['lineage']['new_model_invocations'] != 0
                    or v['lineage']['source_generation'] != children[m]['generation']):
                raise ValueError('selected_market_inheritance_scope')
            s['models'][m] = dict(plan, market_lineage=v['lineage'])
        elif event == 'MODEL_RETAINED':
            if self.identity.get('quality_resume'):
                from app.services.quality_comparison_resume import validate_retained_lineage
            else:
                from app.services.retained_regular_resume import validate_retained_lineage
            market, slot, lineage = v['market'], v['slot'], v['lineage']
            plan = s['models'].get(market, {})
            expected = plan.get('retained_slots', {}).get(slot)
            scope = v['slot_scope']
            if (not (self.identity.get('retained_source') or self.identity.get('quality_resume')) or s['state'] != 'MODEL_BUDGETED' or s['pending']
                    or v['plan'] != plan.get('sha256') or expected is None
                    or slot in s['retained_models'] or slot in s['timeout_attempts']):
                raise ValueError('retained_resume_campaign_slot_scope')
            validate_retained_lineage(lineage, expected, scope)
            if (scope['slot_id'] != slot or scope['market'] != market or scope['plan_sha256'] != v['plan']
                    or any(s['model_outputs'].get(k) != pin for k, pin in scope['dependency_outputs'].items())):
                raise ValueError('retained_resume_campaign_dependencies')
            s['retained_models'][slot] = lineage
            s['model_outputs'][slot] = lineage['output_sha256']
            s['core_scopes'][slot] = scope
        elif event == 'INTENT':
            key, kind, m = v['key'], v['kind'], v['market']
            if s['pending'] or key in s['used'] or m not in children:
                raise ValueError('selected_run_duplicate_or_parallel_intent')
            if kind == 'HTTP':
                p = v['provider']
                if v.get('phase') == 'ONBOARDING':
                    plan = s['onboarding_http_plans'].get(m, {})
                    scope_ok = (v['plan'] == plan.get('sha256') and v['logical_id'] in plan.get('logical_ids', ())
                        and s['state'] in ('APPROVED_FROZEN_RUN', 'REGISTRATION_CAPTURED'))
                else:
                    scope_ok = (required<=set(s['plans']) and m in required and m not in s['captures']
                        and v['plan'] == s['plans'][m])
                if (not scope_ok or (not self.identity.get('runtime_cap') and (
                        s['http_total'] >= self.identity['max_http']
                        or s['http'].get(p, 0) >= self.identity['provider_caps'].get(p, 0)))):
                    raise ValueError('selected_physical_http_scope_or_budget')
                fingerprint = v.get('request_sha256')
                if fingerprint and (m, fingerprint) in s['wire_fingerprints']:
                    raise ValueError('selected_physical_request_already_attempted')
                if fingerprint:
                    s['wire_fingerprints'].append((m, fingerprint))
                if not self.identity.get('runtime_cap'):
                    s['http'][p] = s['http'].get(p, 0) + 1
                    s['http_total'] += 1
                if v.get('phase') != 'ONBOARDING':
                    s['source_http_total'] += 1
            elif kind == 'MODEL':
                from app.services.model_timeout_retry import split_core_retry
                per_ticker = s['models'].get(m, {}).get('b2_retry_binding')
                split_core = split_core_retry(per_ticker)
                child = per_ticker['core_recovery_slots'].get(v['slot']) if split_core else None
                if (s['state'] != 'MODEL_BUDGETED' or v['plan'] != s['models'][m]['sha256']
                        or v['slot'] in s['models'][m].get('retained_slots', {})
                        or set(s['models'][m].get('retained_slots', {})) - s['retained_models'].keys()
                        or (not child and v['slot'] not in s['models'][m]['slot_ids'])
                        or (s['models'][m].get('inherited_market_slot') and not s['models'][m].get('market_lineage'))
                        or s['model_total'] >= self.identity['max_models']):
                    raise ValueError('selected_model_scope_or_budget')
                cap = self.identity.get('timeout_retry_cap',0)
                if cap or per_ticker:
                    from app.services.model_timeout_retry import (market_timeout_retry_cap, stock_slot_retry, all_stage_retry,
                        stage_tail_retry, dependency_skips, initial_stage_done, earlier_stages_done, slot_stage, verify_core_scope, slot_attempt_limit, retry_limit)
                    tail = stage_tail_retry(per_ticker)
                    stock_retry = stock_slot_retry(per_ticker, v['slot'])
                    retry_maximum = per_ticker['maximum'] if all_stage_retry(per_ticker) else self.identity['max_models']
                    if s['model_total'] >= retry_maximum:
                        raise ValueError('selected_model_scope_or_budget')
                    retry_market = self.identity.get('timeout_retry_market','us')
                    market_retry = v['stage']=='MARKET' and market_timeout_retry_cap(
                        per_ticker,retry_cap=cap,retry_market=retry_market)
                    attempt = v['attempt']
                    bound = s['timeout_attempts'].get(v['slot'], [])
                    if tail:
                        accepted = {call['slot'] for k,call in s['used'].items() if k in s['completed']
                                    and call.get('kind')=='MODEL' and call.get('market')==m}
                        accepted.update(s['retained_models'])
                        parked = {sid for sid,old in s['timeout_attempts'].items()
                                  if sid not in s['timeout_exhausted'] and old[-1] in s['timed_out']}
                        if (v['slot'] in dependency_skips(per_ticker,s['timeout_exhausted'],s['core_completed'],s['subject_partitions'])
                                or not split_core and not set(per_ticker['slot_dependencies'][v['slot']])<=accepted
                                or not earlier_stages_done(per_ticker,v['stage'],accepted,s['timeout_exhausted'],s['core_completed'],s['subject_partitions'])
                                or any(slot_stage(per_ticker,sid)!=v['stage'] or len(s['timeout_attempts'][sid]) > retry_limit(per_ticker)
                                       for sid in parked)
                                or (bound and not initial_stage_done(per_ticker,v['stage'],
                                    set(s['timeout_attempts'])|s['retained_models'].keys(),s['timeout_exhausted'],s['core_completed'],s['subject_partitions']))
                                or child and (child['parent_slot'] not in parked
                                    or not initial_stage_done(per_ticker,business_stage(per_ticker),set(s['timeout_attempts'])|s['retained_models'].keys(),
                                                               s['timeout_exhausted'],s['core_completed'],s['subject_partitions']))):
                            raise ValueError('selected_stage_tail_dependency_or_order_gap')
                    if split_core:
                        scope = v['slot_scope']
                        _, timeouts = _core_history(s)
                        if ((scope['slot_id'],scope['stage'],scope['plan_sha256'],scope['market']) != (
                                v['slot'],v['stage'],v['plan'],m)
                                or bound and scope != s['core_scopes'][v['slot']]):
                            raise ValueError('selected_core_singleton_scope_changed')
                        verify_core_scope(per_ticker,scope,accepted=s['model_outputs'],bound=s['core_scopes'],
                            timeouts=timeouts,core_completed=s['core_completed'],subject_partitions=s['subject_partitions'])
                        s['core_scopes'][v['slot']] = scope
                    if (not isinstance(attempt,dict)
                            or v['stage'] != (slot_stage(per_ticker,v['slot']) if per_ticker
                                             else s['models'][m]['slot_stages'].get(v['slot']))
                            or v['slot'] in s['timeout_exhausted']
                            or (not tail and any(key not in s['timeout_exhausted'] and old[-1] in s['timed_out']
                                for key,old in s['timeout_attempts'].items() if key != v['slot']))
                            or key != 'MODEL:'+v['attempt']['attempt_id']
                            or attempt['ordinal'] != len(bound)+1
                            or len(bound) >= (slot_attempt_limit(per_ticker, v['slot']) if per_ticker else 2)
                            or bound and (any(prior not in s['timed_out'] for prior in bound)
                                or (not (stock_retry or market_retry)
                                    if per_ticker else s['retry_used']>=cap)
                                or per_ticker and s['retry_used']>=retry_maximum-per_ticker['base_slots']
                                or retry_market=='kr' and not (market_retry or stock_retry)
                                or (self.identity.get('fresh_timeout_retry_market') and v['stage']!='B2' and not (market_retry or stock_retry))
                                or s['used'][bound[0]]['stage']!=v['stage']
                                or any(s['used'][bound[0]]['attempt'][k]!=attempt[k]
                                    for k in ('prompt_sha256','schema_sha256')))):
                        raise ValueError('selected_model_retry_scope_or_budget')
                    s['retry_used'] += bool(bound or child)
                    s['timeout_attempts'][v['slot']] = [*bound,key]
                s['model_total'] += 1
                s['monitoring_model_total'] += 1
            else: raise ValueError('selected_external_kind')
            s['used'][key] = v
            s['pending'] = key
        elif event == 'RESULT':
            if s['pending'] != v['key']: raise ValueError('selected_result_without_intent')
            call = s['used'][v['key']]
            if self.identity.get('core_timeout_retry_mode') and call.get('kind') == 'MODEL' and v['ok'] is True:
                from app.services.model_execution_plan import _sha
                s['model_outputs'][call['slot']] = _sha(v['model_output_sha256'])
            if failure := v.get('model_failure'):
                from app.services.quality_comparison_failure import validate_local_model_failure
                if (not self.identity.get('quality_source') or call.get('kind') != 'MODEL'
                        or v['ok'] is not False or v.get('optional_unavailable') is not None
                        or (s.get('runtime') or {}).get('pending')):
                    raise ValueError('qc_local_failure_campaign_scope')
                validate_local_model_failure(failure, call['slot_scope'], call['attempt'])
                s.setdefault('local_model_failures', {})[v['key']] = failure
            optional = v.get('optional_unavailable')
            if optional is not None:
                from app.services.campaign_runtime_cap import (optional_dart_result, optional_news_result,
                    optional_night_result, optional_regular_night_result, optional_sec_ttm_result, research_provider_failure)
                attempt = (s.get('runtime') or {}).get('attempts', {}).get(optional, {})
                news = optional_news_result(attempt, self.identity)
                night = optional_night_result(attempt, self.identity)
                dart = optional_dart_result(attempt, self.identity)
                ttm = optional_sec_ttm_result(attempt, self.identity)
                regular_night = optional_regular_night_result(attempt, self.identity)
                isolated = research_provider_failure(attempt, self.identity)
                scope = attempt.get('optional_news' if news else 'optional_night', {})
                expected = 'HTTP:kr:' + attempt['optional_dart'] if dart else 'HTTP:us:' + scope.get('logical_id', '')
                if ttm:
                    expected = 'HTTP:us:' + attempt['optional_sec_ttm']
                if regular_night:
                    expected = 'HTTP:' + attempt['market'] + ':' + attempt['optional_regular_kis_night']
                if isolated:
                    expected = 'HTTP:' + attempt['market'] + ':' + attempt['research_logical_slot']
                if v['ok'] is not False or not (news or night or dart or ttm or regular_night or isolated) or v['key'] != expected:
                    if attempt.get('optional_dart'):
                        raise ValueError('selected_optional_dart_result_not_original_failure')
                    raise ValueError('selected_optional_night_result_not_original_failure'
                        if attempt.get('optional_night') else 'selected_optional_news_result_not_original_429')
                if regular_night and self.identity.get('purpose') == 'EXACT_RESEARCH_NO_SEND':
                    # Only after a verified logical RESULT, never merely on dispatch.
                    s.setdefault('settled_optional_night', {})[optional] = v['key']
            s['pending'] = None
            s['completed'].append(v['key'])
            if not v['ok'] and optional is None:
                s['state'] = 'STOPPED_NO_SEND'
        elif event == 'MODEL_CONFIRMED_TIMEOUT':
            from app.services.model_timeout_retry import validate_timeout

            key, proof = v['key'], v['proof']
            call = s['used'].get(key,{})
            from app.services.model_timeout_retry import timeout_seconds_for_binding
            policy = s['models'].get(call.get('market'), {}).get('b2_retry_binding')
            validate_timeout(proof, expected_timeout_seconds=timeout_seconds_for_binding(policy),
                             execution_profile=(policy or {}).get('execution_profile'))
            if (not (self.identity.get('timeout_retry_cap') or self.identity.get('b2_retry_policy')) or s['state']!='MODEL_BUDGETED'
                    or s['pending']!=key or call.get('kind')!='MODEL'
                    or any(call['attempt'][k]!=proof[k] for k in ('attempt_id','prompt_sha256','schema_sha256'))):
                raise ValueError('selected_model_timeout_not_pending')
            s['timed_out'][key]=proof
            s['pending']=None
        elif event in ('MODEL_B2_TIMEOUT_EXHAUSTED','MODEL_SLOT_TIMEOUT_EXHAUSTED'):
            from app.services.model_timeout_retry import stage_tail_retry, slot_attempt_limit
            slot = v['slot']
            scope = s['models'].get(v['market'],{})
            calls = s['timeout_attempts'].get(slot,())
            cap = self.identity.get('timeout_retry_cap',0)
            per_ticker = scope.get('b2_retry_binding')
            if (not (cap or per_ticker) or s['pending'] or s['state'] != 'MODEL_BUDGETED'
                    or cap and per_ticker
                    or (scope.get('slot_stages',{}).get(slot) not in ('CORE','A','B','B2',BUSINESS,DECISION)
                        or not stage_tail_retry(per_ticker) if event=='MODEL_SLOT_TIMEOUT_EXHAUSTED'
                        else scope.get('slot_stages',{}).get(slot) != 'B2')
                    or slot in s['timeout_exhausted'] or slot in s['semantic_rejected'] or slot in s['format_rejected']
                    or not calls or any(key not in s['timed_out'] for key in calls)
                    or (len(calls)!=slot_attempt_limit(per_ticker, slot) if per_ticker else len(calls)==1 and s['retry_used']<cap)):
                raise ValueError('selected_model_b2_timeout_not_exhausted')
            s['timeout_exhausted'].append(slot)
        elif event in ('MODEL_RETRY_NOT_ATTEMPTED', 'MODEL_SLOT_NOT_ATTEMPTED'):
            from app.services.model_timeout_retry import (ALL_MODEL_STAGE_TWO_RETRY_V2, slot_attempt_limit,
                split_core_retry, verify_core_scope)

            slot, reason = v['slot'], v['reason']
            scope = s['models'].get(v['market'], {})
            policy = scope.get('b2_retry_binding')
            attempts = s['timeout_attempts'].get(slot, [])
            retry = event == 'MODEL_RETRY_NOT_ATTEMPTED'
            if (not policy or policy['policy'] != ALL_MODEL_STAGE_TWO_RETRY_V2
                    or slot not in scope.get('slot_ids', ()) or scope['slot_stages'].get(slot) == 'MARKET'
                    or reason not in ('NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET')
                    or s['pending'] or s['state'] != 'MODEL_BUDGETED'
                    or slot in s['timeout_exhausted'] or slot in s['semantic_rejected'] or slot in s['format_rejected']
                    or (retry and (not 0 < len(attempts) < slot_attempt_limit(policy, slot)
                                   or any(key not in s['timed_out'] for key in attempts)))
                    or (not retry and attempts)
                    or any(key in s['completed'] for key in attempts)):
                raise ValueError('selected_model_unattempted_closure_invalid')
            s['timeout_exhausted'].append(slot)
            s['deferred_not_attempted' if retry else 'not_attempted'][slot] = reason
            if split_core_retry(policy) and not retry:
                _, timeouts = _core_history(s)
                original_scope = v['slot_scope']
                if original_scope.get('slot_id') != slot or original_scope.get('market') != v['market']:
                    raise ValueError('selected_unstarted_scope_mismatch')
                verify_core_scope(policy, original_scope, accepted=s['model_outputs'], bound=s['core_scopes'],
                    timeouts=timeouts, core_completed=s['core_completed'],subject_partitions=s['subject_partitions'])
                s['core_scopes'][slot] = original_scope
        elif event == 'MODEL_CORE_RECOVERY_CLOSED':
            from app.services.model_timeout_retry import core_recovery_closure, initial_stage_done, split_core_retry

            parent = v['slot']
            policy = s['models'].get(v['market'],{}).get('b2_retry_binding')
            if (not split_core_retry(policy) or s['pending'] or s['state'] != 'MODEL_BUDGETED'
                    or parent in s['core_completed'] or not initial_stage_done(policy,business_stage(policy),set(s['timeout_attempts'])|s['retained_models'].keys(),
                        s['timeout_exhausted'],s['core_completed'],s['subject_partitions'])):
                raise ValueError('selected_core_singleton_cannot_close')
            attempts,timeouts = _core_history(s)
            resolved = core_recovery_closure(policy,parent,bound=s['core_scopes'],accepted=s['model_outputs'],
                attempts=attempts,timeouts=timeouts,skipped=v['skipped'],subject_partitions=s['subject_partitions'])
            s['core_completed'][parent] = resolved
            s['timeout_exhausted'].append(parent)
            s['timeout_exhausted'].extend(row['slot_id'] for row in resolved.values()
                                          if row['status'] == 'CORE_UNISSUED_TIMEOUT')
        elif event in ('MODEL_B2_SEMANTIC_REJECTED', 'MODEL_B2_FORMAT_REJECTED'):
            from app.services.model_invocation_journal import validate_semantic_rejection, validate_format_rejection
            from app.services.model_timeout_retry import stage_tail_retry

            key, evidence = v['key'], v['evidence']
            call = s['used'].get(key, {})
            slot = call.get('slot')
            binding = s['models'].get(call.get('market'), {}).get('b2_retry_binding')
            attempts = s['timeout_attempts'].get(slot, ())
            if (not staged or s['state'] != 'MODEL_BUDGETED' or s['pending'] != key
                    or call.get('kind') != 'MODEL' or call.get('stage') != 'B2'
                    or not stage_tail_retry(binding) or slot not in binding['b2_slots']
                    or not call.get('payload_sha256')
                    or slot in s['semantic_rejected'] or slot in s['format_rejected'] or slot in s['timeout_exhausted']
                    or key in s['timed_out'] or key in s['completed'] or not attempts or attempts[-1] != key
                    or any(prior not in s['timed_out'] for prior in attempts[:-1])
                    or (s['runtime'] or {}).get('pending')
                    or (s['runtime'] or {}).get('first_external_failure') is not None):
                raise ValueError('selected_b2_semantic_rejection_not_admissible')
            if event == 'MODEL_B2_SEMANTIC_REJECTED':
                validate_semantic_rejection(evidence, call['attempt'], payload_sha256=call['payload_sha256'])
                s['semantic_rejected'][slot] = evidence
            else:
                validate_format_rejection(evidence, call['attempt'], payload_sha256=call['payload_sha256'])
                if evidence['authorization_sha256'] != call.get('original_authorization_sha256'):
                    raise ValueError('selected_b2_format_rejection_authorization')
                s['format_rejected'][slot] = evidence
            s['pending'] = None
        elif event == 'MODEL_SUBJECT_PARTITION':
            from app.services.model_subject_partition import validate_subject_partition
            key, proof = v['key'], v['proof']
            call = s['used'].get(key, {})
            slot, scope = call.get('slot'), call.get('slot_scope', {})
            attempts = s['timeout_attempts'].get(slot, ())
            if (not staged or s['state'] != 'MODEL_BUDGETED' or s['pending'] != key
                    or call.get('kind') != 'MODEL' or call.get('stage') not in ('CORE', 'A', 'B', BUSINESS, DECISION)
                    or not attempts or attempts[-1] != key or key in s['timed_out'] or key in s['completed']
                    or slot in s['subject_partitions'] or proof.get('slot_id') != slot
                    or any(prior not in s['timed_out'] for prior in attempts[:-1])
                    or (s['runtime'] or {}).get('pending')
                    or (s['runtime'] or {}).get('first_external_failure') is not None):
                raise ValueError('selected_subject_partition_not_admissible')
            validate_subject_partition(proof, call['attempt'], payload_sha256=scope.get('payload_sha256'),
                subjects=scope.get('subjects'), stage=call['stage'])
            s['subject_partitions'][slot] = proof
            s['model_outputs'][slot] = proof['response_sha256']
            s['pending'] = None
            s['completed'].append(key)
        elif event == 'MODEL_OUTPUT_REJECTED':
            key=v['key'];call=s['used'].get(key,{})
            if (not staged or s['pending']!=key or call.get('kind')!='MODEL'
                    or v['reason']!='CANONICAL_OUTPUT_VALIDATION_REJECTED'
                    or (s['runtime'] or {}).get('pending')
                    or (s['runtime'] or {}).get('first_external_failure') is not None):
                raise ValueError('selected_local_model_output_rejection_not_admissible')
            s['pending']=None
            s['completed'].append(key)
            s['failed_markets'].setdefault(call['market'],dict(market=call['market'],reason=v['reason']))
            s['state']=('STOPPED_NO_SEND' if set(s['failed_markets'])|set(s['rendered_markets'])==set(children)
                else 'APPROVED_FROZEN_RUN')
        elif event == 'QUALITY_STAGE_COMPLETE':
            market, stage = v['market'], v['stage']
            accounting = _quality_prefix_accounting(s, self.identity, market, stage)
            if (v['plan_sha256'] != s['models'][market]['sha256'] or v['accounting'] != accounting
                    or not isinstance(v.get('result_sha256'), str) or len(v['result_sha256']) != 64):
                raise ValueError('quality_comparison_stage_completion_binding')
            s['quality_stage_complete'] = deepcopy(v)
            s['state'] = 'QUALITY_STAGE_COMPLETE_NO_SEND'
        elif event == 'RENDER':
            if (s['state'] != 'MODEL_BUDGETED' or s['pending']
                        or any(p.get('inherited_market_slot') and not p.get('market_lineage') for p in s['models'].values())
                        or s['monitoring_model_total'] != sum(r['slots'] for r in s['models'].values())):
                raise ValueError('selected_render_incomplete')
            s['state'] = 'RENDERED_NO_SEND'
        elif event == 'RENDER_MARKET':
            m = v['market']
            completed = [call['slot'] for key,call in s['used'].items() if key in s['completed']
                         and call.get('kind')=='MODEL' and call.get('market')==m]
            completed.extend(s['retained_models'])
            required_slots = set(s['models'].get(m,{}).get('slot_ids',()))
            retry = s['models'].get(m,{}).get('b2_retry_binding')
            if self.identity.get('core_timeout_retry_mode'):
                required_slots.update(retry['core_recovery_slots'].keys() & s['timeout_attempts'].keys())
            omitted = set(v.get('timeout_slots',()))
            semantic = set(v.get('semantic_slots', ()))
            format_failures = set(v.get('format_slots', ()))
            if set(v.get('partition_slots', ())) != set(s['subject_partitions']):
                raise ValueError('selected_partial_render_subject_partition_binding')
            if (omitted != set(s['timeout_exhausted']) or not omitted<=required_slots):
                raise ValueError('selected_partial_render_timeout_binding')
            if semantic != set(s['semantic_rejected']) or omitted & semantic or not semantic <= required_slots:
                raise ValueError('selected_partial_render_semantic_binding')
            if (format_failures != set(s['format_rejected']) or (omitted | semantic) & format_failures
                    or not format_failures <= required_slots):
                raise ValueError('selected_partial_render_format_binding')
            from app.services.model_timeout_retry import dependency_skips
            skipped = dependency_skips(retry,omitted,s['core_completed'],s['subject_partitions'])
            if (not staged or m not in required or m in s['rendered_markets'] or s['pending']
                    or s['state']!='MODEL_BUDGETED' or m not in s['models']
                    or (s['models'][m].get('inherited_market_slot') and not s['models'][m].get('market_lineage'))
                    or len(completed) != len(set(completed))
                    or set(completed) != required_slots - omitted - semantic - format_failures - skipped):
                raise ValueError('selected_market_render_incomplete')
            s['rendered_markets'][m] = v['result_sha256']
            accounted=set(s['rendered_markets'])|set(s['failed_markets'])
            s['state'] = ('STOPPED_NO_SEND' if s['failed_markets'] else 'RENDERED_NO_SEND') if accounted==set(children) else 'APPROVED_FROZEN_RUN'
        elif event == 'MARKET_FAILED':
            m=v['market']
            runtime=s['runtime'] or {}
            if (not staged or m not in required or m not in s['registrations']
                    or m in s['failed_markets'] or m in s['rendered_markets'] or s['pending']
                    or runtime.get('pending') or runtime.get('first_external_failure') is not None
                    or not isinstance(v['reason'],str) or not v['reason']):
                raise ValueError('selected_local_market_failure_not_admissible')
            s['failed_markets'][m]=v
            s['state']='STOPPED_NO_SEND' if set(s['failed_markets'])|set(s['rendered_markets'])==set(children) else 'APPROVED_FROZEN_RUN'
        else: raise ValueError('selected_unknown_run_event')

    def state(self):
        return self._event('OPEN')

    def stop(self, reason):
        return self._event('STOP', reason=reason)

    def before_registration(self, *, approval, permission, generations,revalidation_work_order_sha256=None):
        self._external()
        expected = {m:c['generation'] for m,c in self.identity['children'].items()}
        matches = (bool(generations) and set(generations)<=set(expected)
                   and all(expected[m]==g for m,g in generations.items())) if self.identity.get('staged_markets') else generations==expected
        if (approval is not self.approval or permission.event_id != self.identity['approval_event']
                or set(permission.subjects) != {t for c in self.identity['children'].values() for t in c['subjects']}
                or not matches
                or permission.max_private_export_bytes != self.identity.get('capture_max_private_export_bytes',8*1024*1024)
                or dict(path=str(permission.database), device=permission.device, inode=permission.inode) != self.identity['database_identity']):
            raise ValueError('selected_database_frozen_scope_changed')
        permission.require()
        state = self.state()
        if state['preopen_corrections'] and state['state']=='APPROVED_FROZEN_RUN':
            return
        if revalidation_work_order_sha256 is not None:
            if len(generations)!=1:raise ValueError('selected_single_revalidation_market_required')
            m=next(iter(generations))
            self._event('DB_REVALIDATE',market=m,
                previous_capture_sha256=state['registrations'].get(m,{}).get('sha256'),
                requested_work_order_sha256=revalidation_work_order_sha256)
            return
        self._event('DB_INTENT', **(dict(markets=list(generations)) if self.identity.get('staged_markets') else {}))

    def before_database_open(self):
        self._external()
        state=self.state()
        self._event('DB_OPEN_RESERVED_CONTINUATION' if state['reserved_connection_unentered'] else 'DB_OPEN')

    def correct_preopen_wiring(self, *, evidence_sha256, observed_connections, observed_selects,
                              reserved_argument_failure=False):
        self._external()
        self._event('PREOPEN_CORRECTION', evidence_sha256=evidence_sha256,
            observed_connections=observed_connections, observed_selects=observed_selects,
            reserved_argument_failure=reserved_argument_failure is True)

    def registration_captured(self, receipt):
        selects = sum(r['operation'] == 'SELECT' for r in receipt['query_trace'])
        if (receipt['permission_event'] != self.identity['approval_event'] or receipt['total_changes'] != 0
                or receipt['sqlite_mode'] != 'ro' or receipt['query_only'] is not True
                or receipt.get('private_export',{}).get('max_private_export_bytes',8*1024*1024)
                    != self.identity.get('capture_max_private_export_bytes',8*1024*1024)):
            raise ValueError('selected_original_readonly_receipt_required')
        self._event('REGISTRATION', sha256=digest(receipt), selects=selects, receipt=receipt)

    def bind_source_plan(self, market, plan, *, kis_plan=None):
        self._external()
        c = self.selected_child(market)
        if (plan.market != market or plan.generation_id != c['generation'] or tuple(plan.subjects) != tuple(c['subjects'])
                or any(d.transient_retry_max != 0 for d in plan.descriptors)):
            raise ValueError('selected_request_scope_changed')
        seconds = self.identity.get('routine_us_no_send_source_seconds')
        if (getattr(plan, 'routine_us_no_send_source_seconds', None) != seconds
                or seconds is not None and (market != 'us' or plan.purpose != registration.ROUTINE_SCOPE)):
            raise ValueError('selected_routine_source_plan_approval_mismatch')
        from app.services.exact_research_admission import PURPOSE
        if (plan.purpose == PURPOSE) != (self.identity.get('purpose') == PURPOSE):
            raise ValueError('selected_research_plan_admission_mismatch')
        bound = {}
        if self.identity.get('plan_http_market'):
            from app.services.selected_source_plan import SelectedRequestPlan, request_budget, request_http_slots
            if (self.approval is None or type(plan) is not SelectedRequestPlan or self.identity['plan_http_market'] != market
                    or (digest(kis_plan) if kis_plan is not None else None) != plan.kis_plan_sha256):
                raise ValueError('selected_regular_frozen_source_and_kis_required')
            bound = dict(http_budget=request_budget({'plan': plan}, kis_plan), http_slots=request_http_slots(plan))
        self._event('PLAN', market=market, sha256=plan.plan_sha256, **bound)

    def source_captured(self, market):
        self._event('CAPTURE', market=market)


    def source_owned(self, child):
        child.verify()
        c = self.selected_child(child.market)
        a = child.owner.acceptance()
        state = self.state()
        source_admission = state['research_source_admission'] or (state['registrations'][child.market]['sha256']
            if self.identity.get('staged_markets') else state['registration'])
        if (a['generation_id'] != c.get('execution_generation',c['generation'])
                or a['source_generation_id'] != c['generation'] or a['subjects'] != list(c['subjects'])
                or a['registration_capture_receipt_sha256'] != source_admission
                or a['request_plan_sha256'] != state['plans'].get(child.market)):
            raise ValueError('selected_admitted_child_scope_changed')
        self._event('SOURCE', market=child.market, sha256=digest(a))

    def bind_model_plan(self, child, *, inherited_market=False):
        child.verify()
        if self.identity.get('runtime_policy'):
            from app.services.analysis_execution_policy import validate_runtime_policy
            validate_runtime_policy(self.identity['runtime_policy'], child.plan.execution_profile)
        if child.plan.topology != self.identity.get('analysis_topology', LEGACY):
            raise ValueError('selected_model_topology_not_frozen')
        if digest(child.owner.acceptance()) != self.state()['sources'].get(child.market):
            raise ValueError('selected_model_admitted_source_changed')
        if child.plan.topology == INTEGRATED:
            # Retain the already frozen plan for cold readback. This document is
            # evidence only; no approval or dispatch authority is reconstructed.
            from app.services.unified_run_artifacts import durable_json, load_json
            retained = dict(model_plan=child.plan.to_dict(), sha256=child.plan.sha256)
            path = self.path.parent / 'model-plan.json'
            if any(p.is_symlink() for p in (path, *path.parents)):
                raise ValueError('selected_retained_model_plan_symlink')
            if path.exists():
                if load_json(path) != retained:
                    raise ValueError('selected_retained_model_plan_changed')
            else:
                durable_json(path, retained, exclusive=True)
        slots = [s.slot_id for s in child.plan.slots]
        extra = {}
        if self.identity.get('timeout_retry_cap') or self.identity.get('b2_retry_policy'):
            extra['slot_stages'] = {s.slot_id:s.stage for s in child.plan.slots}
        if self.identity.get('b2_retry_policy'):
            from app.services.model_timeout_retry import b2_retry_binding
            extra['b2_retry_binding'] = b2_retry_binding(child.plan,self.identity['b2_retry_policy'])
        if self.identity.get('retained_source'):
            from app.services.retained_regular_resume import map_retained_bindings
            extra['retained_slots'] = map_retained_bindings(child.plan, self.identity['retained_source']['models'])
        if self.identity.get('quality_resume'):
            from app.services.quality_comparison_resume import map_retained_bindings, prefix_stages
            proof = self.identity['quality_resume']
            mapped = map_retained_bindings(child.plan, proof['models'])
            if (set(mapped) != {s.slot_id for s in child.plan.slots if s.stage in prefix_stages(proof['restart_stage'])}
                    or child.plan.execution_profile != proof['execution_profile']):
                raise ValueError('qc_resume_new_plan_scope_changed')
            extra['retained_slots'] = mapped
        if self.identity.get('quality_source') and inherited_market:
            raise ValueError('quality_comparison_full_chain_has_no_inherited_model_outputs')
        if inherited_market:
            markets = [s.slot_id for s in child.plan.slots if s.stage == 'MARKET']
            if child.market != 'kr' or len(markets) != 1:
                raise ValueError('selected_inherited_market_requires_single_kr_slot')
            slots.remove(markets[0])
            extra['inherited_market_slot'] = markets[0]
        self._event('MODEL_PLAN', market=child.market, sha256=child.plan.sha256, slots=len(slots),
            slot_ids=slots, **extra)

    def inherit_market(self, plan, slot, lineage):
        self._external()
        self._event('MODEL_INHERIT_MARKET', market=slot['market'], plan=plan.sha256,
            slot=slot['slot_id'], lineage=lineage)

    def admit_retained_source(self, child):
        self._external()
        child.verify()
        self._event('RETAINED_SOURCE_ADMITTED', market=child.market, receipt=child.owner.acceptance())

    def admit_quality_source(self, child):
        self._external()
        child.verify()
        self._event('QUALITY_SOURCE_ADMITTED', market=child.market, receipt=child.owner.acceptance())

    def finish_quality_stage(self, child, stage, result):
        """Finish an isolated fresh-call prefix without operational render status."""
        from app.services.research_no_send_run import MarketResearchChild
        if (type(child) is not MarketResearchChild or result.get('status') != 'QUALITY_STAGE_COMPLETE_NO_SEND'
                or result.get('NO_SEND') is not True or result.get('through_stage') != stage):
            raise ValueError('quality_comparison_stage_terminal_required')
        child.verify()
        state = self.state()
        if (digest(child.owner.acceptance()) != state['sources'].get(child.market)
                or child.plan.sha256 != state['models'].get(child.market, {}).get('sha256')):
            raise ValueError('quality_comparison_stage_child_changed')
        accounting = _quality_prefix_accounting(state, self.identity, child.market, stage)
        return self._event('QUALITY_STAGE_COMPLETE', market=child.market, stage=stage,
            plan_sha256=child.plan.sha256, accounting=accounting, result_sha256=digest(result))

    def inherit_retained(self, plan, slot, lineage):
        self._external()
        self._event('MODEL_RETAINED', market=slot['market'], plan=plan.sha256,
            slot=slot['slot_id'], slot_scope=slot, lineage=lineage)

    def model_subject_partition(self, key, proof):
        self._external()
        self._event('MODEL_SUBJECT_PARTITION', key=key, proof=proof)

    def before_http(self, *, market, provider, logical_id, plan_sha256):
        self._external_http(require_registration=True)
        key = f'HTTP:{market}:{logical_id}'
        self._event('INTENT', key=key, kind='HTTP', market=market, provider=provider, plan=plan_sha256)
        return key

    def before_model(self, plan, slot, *, attempt=None):
        self._external()
        state = self.state()
        runtime = state.get('runtime') or {}
        if (runtime.get('first_external_failure') is not None
                or (self.identity.get('staged_markets') and runtime.get('pending'))):
            raise ValueError('selected_external_failure_blocks_model')
        key = f'MODEL:{plan.cohort.run_id}:{slot["slot_id"]}'
        extra={}
        if attempt is not None:
            if not (self.identity.get('timeout_retry_cap') or self.identity.get('b2_retry_policy')):
                raise ValueError('selected_model_attempt_not_approved')
            key='MODEL:'+attempt['attempt_id']
            extra=dict(attempt=attempt,stage=slot['stage'])
            from app.services.model_timeout_retry import stage_tail_retry

            if self.identity.get('core_timeout_retry_mode'):
                from app.services.model_execution_plan import validate_slot_scope
                validate_slot_scope(plan,slot)
                extra['slot_scope'] = slot
            if (slot['stage'] == 'B2'
                    and stage_tail_retry(state['models'].get(slot['market'], {}).get('b2_retry_binding'))):
                extra['payload_sha256'] = slot['payload_sha256']
                if 'original_authorization_sha256' in slot:
                    extra['original_authorization_sha256'] = slot['original_authorization_sha256']
        self._event('INTENT', key=key, kind='MODEL', market=slot['market'], slot=slot['slot_id'], plan=plan.sha256, **extra)
        return key

    def model_confirmed_timeout(self, key, proof):
        self._external()
        self._event('MODEL_CONFIRMED_TIMEOUT',key=key,proof=proof)

    def model_b2_semantic_rejected(self, key, evidence):
        self._external()
        self._event('MODEL_B2_SEMANTIC_REJECTED', key=key, evidence=evidence)

    def model_b2_format_rejected(self, key, evidence):
        self._external()
        self._event('MODEL_B2_FORMAT_REJECTED', key=key, evidence=evidence)

    def model_b2_timeout_exhausted(self, slot):
        self._external()
        self._event('MODEL_B2_TIMEOUT_EXHAUSTED',market=slot['market'],slot=slot['slot_id'])

    def model_slot_timeout_exhausted(self, slot):
        self._external()
        self._event('MODEL_SLOT_TIMEOUT_EXHAUSTED',market=slot['market'],slot=slot['slot_id'])

    def model_core_recovery_closed(self, market, parent_id, skipped):
        self._external()
        self._event('MODEL_CORE_RECOVERY_CLOSED',market=market,slot=parent_id,skipped=skipped)

    def model_retry_not_attempted(self, slot, reason):
        self._external()
        self._event('MODEL_RETRY_NOT_ATTEMPTED', market=slot['market'], slot=slot['slot_id'], reason=reason)

    def model_slot_not_attempted(self, slot, reason):
        self._external()
        self._event('MODEL_SLOT_NOT_ATTEMPTED', market=slot['market'], slot=slot['slot_id'], reason=reason,
                    slot_scope=slot)

    def before_onboarding_model(self, *, market, ticker, stage, payload_sha256):
        self._external()
        runtime = self.state().get('runtime') or {}
        if (runtime.get('first_external_failure') is not None
                or (self.identity.get('staged_markets') and runtime.get('pending'))):
            raise ValueError('selected_external_failure_blocks_model')
        key = f'ONBOARDING:{self.identity["children"][market]["generation"]}:{ticker}:{stage}'
        self._event('ONBOARDING_INTENT', key=key, market=market, ticker=ticker,
            stage=stage, payload_sha256=payload_sha256)
        return key

    def onboarding_model_result(self, key, *, ok, output_sha256, error_type=None):
        self._event('ONBOARDING_RESULT', key=key, ok=ok is True,
            output_sha256=output_sha256, error_type=error_type)

    def fail_onboarding_subject(self, *, market, ticker, error_type):
        self._event('ONBOARDING_SUBJECT_FAILED', market=market, ticker=ticker, error_type=error_type)

    def bind_onboarding_http_plan(self, *, market, plan_sha256, logical_ids):
        self._external()
        self._event('ONBOARDING_HTTP_PLAN', market=market, sha256=plan_sha256, logical_ids=list(logical_ids))

    def _external_http(self, *, require_registration):
        self._external()
        if self.identity.get('quality_source'):
            raise ValueError('quality_comparison_has_no_financial_or_database_authority')
        if self.identity.get('retained_source'):
            raise ValueError('retained_resume_has_no_financial_or_database_authority')
        state = self.state()
        if self.identity.get('source_admission_sha256'):
            cutoff = state['research_source_cutoff']
            if (not require_registration or not cutoff
                    or datetime.now(timezone.utc) < datetime.fromisoformat(cutoff)):
                raise ValueError('exact_research_source_cutoff_not_reached')
            return
        receipt = state['registration_receipt']
        if ((require_registration and receipt is None) or (receipt is not None and
                (require_registration or not self.identity.get('staged_markets')) and
                datetime.now(timezone.utc) >= datetime.fromisoformat(receipt['cutoff'])+timedelta(hours=1))):
            raise ValueError('selected_original_registration_http_window_expired')

    def before_onboarding_database(self, operation, *, units=1):
        self._external()
        return self._event('ONBOARDING_DB', operation=operation, units=units)

    def before_onboarding_http(self, *, market, provider, logical_id, plan_sha256, request_sha256=None):
        self._external_http(require_registration=False)
        key = f'HTTP:ONBOARDING:{market}:{logical_id}'
        self._event('INTENT', key=key, kind='HTTP', phase='ONBOARDING', market=market,
            provider=provider, plan=plan_sha256, logical_id=logical_id, request_sha256=request_sha256)
        return key

    def result(self, key, *, ok, optional_unavailable=None, model_output_sha256=None, model_failure=None):
        pins = {'model_output_sha256':model_output_sha256} if model_output_sha256 is not None else {}
        if model_failure is not None:
            pins['model_failure'] = model_failure
        self._event('RESULT', key=key, ok=ok is True, **(
            {'optional_unavailable': optional_unavailable} if optional_unavailable is not None else {}), **pins)

    def reject_model_output(self,key):
        return self._event('MODEL_OUTPUT_REJECTED',key=key,reason='CANONICAL_OUTPUT_VALIDATION_REJECTED')

    def rendered(self, master, results):
        result = master.combine(results)
        self._event('RENDER', messages_sha256=result['messages_sha256'])
        return result

    def select_registered_subjects(self, market, owner):
        """Bind only the original current Owner's subset; never activate a row."""
        self._external()
        _, receipt = registration._state(owner)
        registration.require_generation(owner,self.identity['children'][market]['generation'],
            purpose=registration.ROUTINE_SCOPE if self.identity.get('routine_us_no_send_source_seconds') is not None else registration.SCOPE)
        if receipt.get('routine_us_no_send_source_seconds') != self.identity.get('routine_us_no_send_source_seconds'):
            raise ValueError('selected_routine_registration_approval_mismatch')
        state = self.state()
        if (receipt['market']!=market or receipt['approval_event']!=self.identity['approval_event']
                or receipt['capture_receipt_sha256']!=state['registrations'].get(market,{}).get('sha256')):
            raise ValueError('selected_registered_subset_owner_mismatch')
        if market in state['selected_subjects']:
            if (market not in state['registration_revalidations']
                    or state['selected_subjects'][market]!=sorted(receipt['bindings'])):
                raise ValueError('selected_revalidation_subjects_changed')
            return
        self._event('REGISTERED_SUBJECTS',market=market,subjects=sorted(receipt['bindings']),
            capture_sha256=receipt['capture_receipt_sha256'])

    def selected_child(self, market):
        child = deepcopy(self.identity['children'][market])
        if self.identity.get('staged_markets'):
            subjects = self.state()['selected_subjects'].get(market)
            if not subjects:
                raise ValueError('selected_current_registered_subset_required')
            child['subjects'] = subjects
        return child

    def rendered_market(self, child, result):
        """Original per-market terminal, without pretending the other window ran."""
        from app.services.research_no_send_run import PARTIAL, TERMINAL, RESEARCH_STAGES, MarketResearchChild
        if not isinstance(child,MarketResearchChild):
            raise ValueError('selected_original_market_child_required')
        binding = child.binding()
        messages = result.get('messages',[])
        partial = result.get('status') == PARTIAL
        omissions = result.get('unissued',{}) if partial else {}
        if child.plan.cohort.limitation_subjects:
            from app.services.model_execution_plan import verify_mixed_render

            if result.get('status') not in {TERMINAL, PARTIAL}:
                raise ValueError('selected_mixed_limitation_terminal_required')
            verify_mixed_render(child.plan, messages, result.get('limitation_receipts',{}), omitted=omissions,
                include_summary=child.include_summary)
        from app.services.model_timeout_retry import (B2_OUTPUT_OMISSION_STATUSES, B2_SEMANTIC_REJECTED,
            b2_rejection_status, timeout_omissions)
        from app.services.model_subject_partition import OMISSION_STATUSES, partition_omissions

        b2_slots = {s.subjects[0]:s.slot_id for s in child.plan.slots if is_decision(s.stage)}
        if child.plan.batch_local_dependencies:
            state = self.state()
            roots = set(state['timeout_exhausted'])
            expected = {t:(s.slot_id,s.stage+'_UNISSUED_TIMEOUT')
                        for s in child.plan.slots if s.slot_id in roots for t in s.subjects}
            rejected = {**state['semantic_rejected'], **state['format_rejected']}
            expected_rejected = {t:dict(status=b2_rejection_status(rejected[slot]), slot_id=slot,
                **rejected[slot]) for t, slot in b2_slots.items() if slot in rejected}
            output_rejected = {t:row for t,row in omissions.items() if row.get('status') in B2_OUTPUT_OMISSION_STATUSES}
            partition_rejected = {t:row for t,row in omissions.items() if row.get('status') in OMISSION_STATUSES}
            attempts,_ = _core_history(state)
            expected_partitions = partition_omissions(child.plan,state['subject_partitions'],state['core_scopes'],attempts)
            if partition_rejected != expected_partitions:
                raise ValueError('selected_subject_partition_terminal_mismatch')
            timed_out = {t:row for t,row in omissions.items() if t not in output_rejected and t not in partition_rejected}
            if child.plan.core_timeout_retry_mode:
                attempts,_ = _core_history(state)
                valid_omissions = output_rejected == expected_rejected and timed_out == timeout_omissions(
                    child.plan, roots, state['core_scopes'], attempts, core_completed=state['core_completed'],
                    deferred_not_attempted=state['deferred_not_attempted'], not_attempted=state['not_attempted'])
            else:
                from app.services.model_timeout_retry import ALL_MODEL_STAGE_TWO_RETRY_V2
                maximum_attempts = 3 if self.identity.get('b2_retry_policy') == ALL_MODEL_STAGE_TWO_RETRY_V2 else 2
                for ticker, (slot, status) in list(expected.items()):
                    if slot in state['not_attempted']:
                        expected[ticker] = (slot, status.split('_')[0]+'_'+state['not_attempted'][slot])
                valid_omissions = (output_rejected == expected_rejected
                    and {t:(row.get('slot_id'),row.get('status')) for t,row in timed_out.items()} == expected
                    and all(row.get('attempts') == (0 if row['slot_id'] in state['not_attempted'] else
                        len(state['timeout_attempts'].get(row['slot_id'], ())))
                        and (row.get('attempts') == maximum_attempts or
                             row['slot_id'] in state['not_attempted'] or
                             row.get('retry_not_attempted') == state['deferred_not_attempted'].get(row['slot_id'])
                             and row['slot_id'] in state['deferred_not_attempted'])
                        for row in timed_out.values()))
        else:
            valid_omissions = set(omissions)<=set(b2_slots) and all(
                row.get('slot_id')==b2_slots[t] and row.get('status')=='B2_UNISSUED_TIMEOUT'
                for t,row in omissions.items())
        if (partial and (not (self.identity.get('timeout_retry_cap') or self.identity.get('b2_retry_policy')) or not omissions
                or result.get('expected_message_count')!=len(binding['message_ids']) or not valid_omissions)
                or child.plan.batch_local_dependencies and not valid_omissions):
            raise ValueError('selected_partial_market_terminal_scope')
        if (result.get('status') not in {TERMINAL,PARTIAL} or result.get('child_binding')!=binding
                or result.get('normal_messages_sent') is not False
                or result.get('messages_sha256')!=digest(messages)
                or sorted(r['message_id'] for r in messages)!=sorted(set(binding['message_ids'])-set(omissions))
                or any(r.get('NO_SEND') is not True for r in messages)
                or [r.get('stage') for r in result.get('stage_receipts',[])]!=list(research_stages(child.plan.topology))
                or any(r.get('status')!='PASS' for r in result['stage_receipts'])):
            raise ValueError('selected_original_market_terminal_required')
        timeout_slots = {row['slot_id'] for row in omissions.values()
                         if row['status'] not in B2_OUTPUT_OMISSION_STATUSES | OMISSION_STATUSES}
        if child.plan.core_timeout_retry_mode:
            timeout_slots = roots
        semantic_slots = {row['slot_id'] for row in omissions.values() if row['status'] == B2_SEMANTIC_REJECTED}
        format_slots = {row['slot_id'] for row in omissions.values()
                        if row['status'] in B2_OUTPUT_OMISSION_STATUSES - {B2_SEMANTIC_REJECTED}}
        extra = dict(timeout_slots=sorted(timeout_slots)) if timeout_slots else {}
        if self.state()['subject_partitions']:
            extra['partition_slots'] = sorted(self.state()['subject_partitions'])
        if semantic_slots:
            extra['semantic_slots'] = sorted(semantic_slots)
        if format_slots:
            extra['format_slots'] = sorted(format_slots)
        self._event('RENDER_MARKET',market=child.market,result_sha256=digest(result), **extra)
        return result

    def market_failed(self, market, reason):
        """Record a local data/contract failure without clearing a hard STOP."""
        self._external()
        return self._event('MARKET_FAILED',market=market,reason=reason)


class OnboardingCampaignTransport(httpx.AsyncBaseTransport):
    """Count onboarding wires through existing provider transport-injection ports."""
    def __init__(self, *, ledger, market, plan_sha256, routes, inner):
        frozen = ledger.state()['onboarding_http_plans'].get(market, {})
        route_ids = [identity for r in routes for identity in self._ids(r)]
        if (frozen.get('sha256') != plan_sha256
                or set(route_ids) != set(frozen.get('logical_ids', []))
                or len(route_ids) != len(frozen.get('logical_ids', []))):
            raise ValueError('onboarding_http_exact_frozen_routes_required')
        self.ledger, self.market, self.plan = ledger, market, plan_sha256
        self.routes, self.inner = deepcopy(routes), inner

    @staticmethod
    def _ids(route):
        maximum = route.get('maximum_attempts', 1)
        if type(maximum) is not int or not 1 <= maximum <= 1000:
            raise ValueError('onboarding_http_finite_route_cap_required')
        return [route['logical_id'] if maximum == 1 else route['logical_id']+':'+str(i)
                for i in range(maximum)]

    async def handle_async_request(self, request):
        matches = [route for route in self.routes if
            (request.method, request.url.host) == (route['method'], route['host'])
            and (request.url.path == route.get('path') or (
                route.get('path_prefix') and request.url.path.startswith(route['path_prefix'])))
            and all(request.url.params.get(key) == value for key,value in route.get('public_params', {}).items())]
        if len(matches) != 1:
            raise ValueError('onboarding_http_outside_frozen_plan')
        route = matches[0]
        used = self.ledger.state()['used']
        identity = next((i for i in self._ids(route)
            if f'HTTP:ONBOARDING:{self.market}:{i}' not in used), None)
        if identity is None:
            raise ValueError('onboarding_http_finite_route_exhausted')
        # Persist public request identity, never credentials, headers or auth body.
        from app.services.unified_run_artifacts import SECRET_KEY
        public = sorted((k,v) for k,v in request.url.params.multi_items() if not SECRET_KEY.search(k))
        fingerprint = digest((request.method,request.url.host,request.url.path,public))
        key = self.ledger.before_onboarding_http(market=self.market, provider=route['provider'],
            logical_id=identity, plan_sha256=self.plan, request_sha256=fingerprint)
        try:
            response = await self.inner.handle_async_request(request)
        except BaseException:
            self.ledger.result(key, ok=False)
            raise
        self.ledger.result(key, ok=200 <= response.status_code < 300)
        return response

    async def aclose(self):
        # Existing short-lived provider clients do not own the campaign wire.
        pass
