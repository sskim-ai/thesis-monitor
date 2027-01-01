"""Concrete runtime ports under qualification; live selection stays fail-closed.

SourceBackend must still be qualified against the complete canonical acquisition
DAG before this bridge can be registered by the production launcher.
"""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol

from app.services.production_b2_execution import (
    B2OutputReject, ModelTransportError, SemanticReject, authorize_b2, execute_b2,
    verify_b2_output_rejection,
)
from app.services.production_message_renderer import market_message, stock_message
from app.services.production_monitoring_session import ProductionMonitoringSession
from app.services.fixture_context_authority import reject_test_only_production
from app.services.production_runtime_preflight import runtime_preflight
from app.services.production_source_execution import ProductionCollection, ProductionSnapshotPolicy, validate_production_collection
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_runtime_v2 import CONTRACT, STAGES, StageResultV2, validate_stage_v2
from app.services.unified_snapshot_contract import digest
from app.services import new_buyer_base_contract as wire
from app.services.production_model_profile import sol_high
from app.services.model_timeout_retry import retry_limit
from app.services import new_buyer_request_owner as canonical_b2
from app.services.core_business_facets_wire import decode_response
from app.services.analysis_topology import (INTEGRATED, BUSINESS, DECISION, is_business, request_topology, business_stage)


async def execute_stage_tail(items, issue, *, budget, allow_b2_output_rejection=False):
    """Initial calls, then FIFO rounds of only locally proved, reaped timeouts."""
    from app.services.model_timeout_retry import retry_limit
    from app.services.production_model_transport import ModelDeadlineBeforeDispatch

    rows = {}
    pending = list(items)
    rounds = retry_limit(getattr(budget, 'b2_retry_policy', None))
    for round_index in range(rounds + 1):
        following = []
        for slot, item in pending:
            try:
                rows[slot] = await issue(item, round_index > 0)
            except B2OutputReject as exc:
                if not allow_b2_output_rejection:
                    raise
                semantic = exc.classification == 'SEMANTIC_REJECT'
                proof = (budget.semantic_rejected if semantic else budget.format_rejected).get(slot, {})
                if (proof.get('attempts') != exc.ordinal
                        or proof.get('classification', 'SEMANTIC_REJECT') != exc.classification):
                    raise
            except ModelDeadlineBeforeDispatch:
                if round_index == 0:
                    if not hasattr(budget, 'close_unstarted_slot'):
                        raise
                    budget.close_unstarted_slot(slot, 'NOT_ATTEMPTED_DEADLINE')
                else:
                    budget.close_deferred_retry(slot, 'NOT_ATTEMPTED_DEADLINE')
            except ModelTransportError as exc:
                if getattr(exc, 'slot_id', None) != slot or not getattr(exc, 'confirmed_timeout', None):
                    raise
                if getattr(exc, 'deferred_retry_pending', False):
                    if round_index >= rounds:
                        raise ValueError('model_retry_policy_exhaustion_gap') from exc
                    following.append((slot, item))
                elif slot not in budget.exhausted:
                    raise
        pending = following
        if not pending:
            break
    return rows


class SourceBackend(Protocol):
    async def policy(self, market, session, run_id) -> ProductionSnapshotPolicy: ...
    async def collect(self, request, directory: Path) -> ProductionCollection: ...
    def verify(self, collection: ProductionCollection) -> dict: ...


class ProductionRuntimeBridgeV1:
    """Implements PipelinePorts without owning economic rules or implicit I/O."""

    def __init__(self, *, settings, sources: SourceBackend, model, delivery, clock,
                 authority_native_v2=False, native_owner_parents=None, execution_profile=None):
        self.execution_profile = sol_high(execution_profile) if execution_profile is not None else None
        if self.execution_profile is not None and getattr(model, 'execution_profile', None) != self.execution_profile:
            raise ValueError('production_bridge_transport_profile_mismatch')
        if type(authority_native_v2) is not bool:
            raise ValueError('explicit_native_bridge_gate_required')
        if not authority_native_v2 and native_owner_parents is not None:
            raise ValueError('native_parent_requires_explicit_bridge_gate')
        if authority_native_v2:
            from app.services.native_owner_session import BackendOwnerParent
            if not native_owner_parents or any(not isinstance(p, BackendOwnerParent) for p in native_owner_parents.values()):
                raise ValueError('backend_parent_capabilities_required')
        self._native_owner_parents = dict(native_owner_parents or {})
        self.settings, self.sources, self.model, self.delivery, self.clock = settings, sources, model, delivery, clock
        self.policies = {}

    async def policy(self, market, session, run_id):
        policy = await self.sources.policy(market, session, run_id)
        if not isinstance(policy, ProductionSnapshotPolicy):
            raise ValueError('production_source_policy_required')
        runtime_preflight(self.settings, policy)
        self.model.bind_cycle(market=market, run_id=run_id)
        self.policies[run_id] = policy
        return policy

    async def collect(self, request, directory):
        reject_test_only_production(request)
        policy = self.policies[request['run_id']]
        if request['contract'] != CONTRACT or request['policy_sha256'] != digest(policy.model_dump(mode='json')):
            raise ValueError('production_collect_policy_drift')
        runtime_preflight(self.settings, policy)
        result = await self.sources.collect(deepcopy(request), directory)
        if not isinstance(result, ProductionCollection):
            raise ValueError('production_source_envelope_required')
        return result

    async def _invoke(self, session, stage, request, directory, *, deferred_retry=False):
        from app.services.production_model_transport import CoreRecoveryDeadlineBeforeDispatch
        reject_test_only_production(request)
        if self._native_owner_parents:
            raise ValueError('offline_native_parent_requires_explicit_native_response_path')
        payload = deepcopy(request['payload'])
        profile = getattr(self, 'execution_profile', None)
        scope = {}
        budget = getattr(self.model, 'call_budget', None)
        dynamic = profile is not None and budget is not None and budget.plan is not None
        if profile:
            if dynamic:
                session.verify_model_build(stage, request)
                if deferred_retry:
                    matches = [row for row in budget.bound.values()
                               if row['stage']==stage and row['batch_id']==request['batch']
                               and row['subjects']==list(request['subjects'])]
                    if (len(matches)!=1 or matches[0]['payload_sha256']!=digest(payload)
                            or matches[0]['build_receipt_sha256']!=digest(request)):
                        raise ValueError('production_deferred_request_drift')
                    scope['slot_scope'] = matches[0]
                    scope['deferred_retry'] = True
                else:
                    scope['slot_scope'] = budget.bind_stage(stage, request)
            else:
                subjects = request['subjects']
                if stage != 'MARKET' and len(subjects) != 1:
                    raise ValueError('sol_high_multi_subject_batch_outside_four_panel_plan')
                scope['panel'] = session.market.upper() + '_MARKET' if stage == 'MARKET' else subjects[0]
        if dynamic and not deferred_retry and getattr(budget, 'retained_origin', None) is not None:
            retained = budget.replay_retained(session=session, stage=stage, request=request, directory=directory)
            if retained is not None:
                return retained
        retry_ordinal = (len(budget.attempts[scope['slot_scope']['slot_id']]) + 1
                         if deferred_retry and dynamic else 2)
        for index in ((retry_ordinal,) if deferred_retry else range(1, 2 if profile else 4)):
            transport_failure = None
            path = directory / ('attempt-'+str(index))
            receipt = dict(request_sha256=digest(payload), classification='INTENT', ordinal=index)
            if (lineage := scope.get('slot_scope', {}).get('core_recovery')) is not None:
                receipt['core_recovery'] = lineage
                if lineage.get('max_subject_attempts') == 3:
                    receipt['subject_attempt_ordinal'] = index + 1
            durable_json(path/'intent.json', receipt, exclusive=True)
            try:
                from app.services.research_no_send_run import current_stage_timer
                call = self.model.request(deepcopy(payload),
                    model=profile.model if profile else 'gpt-5.6-sol',
                    effort=profile.effort if profile else 'xhigh', timeout=profile.timeout_seconds if profile else 600, stage=stage, **scope)
                try:
                    raw = await call if current_stage_timer() is not None else await asyncio.wait_for(call, profile.timeout_seconds if profile else 600)
                finally:
                    obs = getattr(self.model, 'observations', {}).get(scope.get('panel'))
                    if obs and obs.get('request_sha256') == receipt['request_sha256']:
                        receipt['execution_observation'] = obs
            except CoreRecoveryDeadlineBeforeDispatch as exc:
                receipt.update(classification='NOT_DISPATCHED', physical_call_consumed=False,
                    reason=str(exc), error_type=type(exc).__name__)
                durable_json(path/'receipt.json', receipt, exclusive=True)
                raise
            except (ModelTransportError, TimeoutError) as exc:
                transport_failure = exc
                receipt.update(classification='TRANSPORT_FAILURE', error_type=type(exc).__name__)
                if getattr(exc, 'diagnosis', None) is not None:
                    receipt['diagnosis'] = exc.diagnosis
                for key in ('cli_returncode','worker_returncode'):
                    if hasattr(exc,key):
                        receipt[key]=getattr(exc,key)
                if getattr(exc, 'confirmed_timeout', None) is not None and getattr(budget, 'split_core', False) and is_business(stage):
                    receipt['confirmed_timeout'] = exc.confirmed_timeout
                # Close only a proved, reaped local failure; never retry it.
                ledger = getattr(budget, 'run_ledger', None)
                if (dynamic and isinstance(exc, ModelTransportError)
                        and ledger is not None and ledger.identity.get('quality_source')
                        and budget.plan.topology == INTEGRATED and not getattr(exc, 'confirmed_timeout', None)):
                    from app.services.quality_comparison_failure import (
                        pre_cli_failure_proof, usage_limit_proof, WORKER_PRE_CLI_REJECTED)
                    slot = scope['slot_scope']
                    attempt = budget.active_attempts.get(slot['slot_id'])
                    obs = receipt.get('execution_observation')
                    if attempt and obs:
                        inspect_failure = (pre_cli_failure_proof if str(exc) == WORKER_PRE_CLI_REJECTED
                                           else usage_limit_proof)
                        proof = inspect_failure(Path(self.model.runtime_root)/attempt['attempt_id'],
                            scope=slot, attempt=attempt, observation=obs)
                        if proof is not None:
                            receipt['local_failure'] = proof
                            durable_json(path/'receipt.json', receipt, exclusive=True)
                            budget.record_local_qc_failure(slot['slot_id'], proof)
                            error = ModelTransportError(proof['classification'])
                            error.diagnosis = dict(classification=proof['classification'], provider_text_exported=False,
                                remote_completion_and_billing='UNOBSERVED',
                                **{k: proof[k] for k in ('boundary', 'reason') if k in proof})
                            raise error from exc
            else:
                if not isinstance(raw, bytes):
                    raise TypeError('production_raw_response_required')
                durable_bytes(path/'response.raw', raw, exclusive=True)
                receipt['raw_sha256'] = hashlib.sha256(raw).hexdigest()
                isolate = (dynamic and getattr(budget, 'split_core', False) and stage in ('CORE', 'A', 'B', BUSINESS, DECISION)
                           and (getattr(self, 'child_binding', {}).get('include_summary') is True
                                or stage in (BUSINESS, DECISION))
                           and getattr(session, 'batch_local_dependencies', False))
                try:
                    output = decode_response(raw, stage=stage,
                        output_projection=request.get('output_projection'))
                except (ValueError, UnicodeError):
                    if isolate:
                        return self._isolated_result(session, stage, request, None, path, receipt,
                            budget=budget, slot_scope=scope['slot_scope'], response_form_failure=True)
                    receipt['classification'] = 'RESPONSE_FORM_FAILURE'
                else:
                    if isolate:
                        return self._isolated_result(session, stage, request, output, path, receipt,
                            budget=budget, slot_scope=scope['slot_scope'])
                    if wire.validate_json_schema(output, payload['response_schema']):
                        receipt['classification'] = 'PROVIDER_SCHEMA_FAILURE'
                    else:
                        try:
                            session.accept(stage, request, output)
                        except (ValueError, AssertionError) as exc:
                            receipt.update(classification='SEMANTIC_REJECT', error_type=type(exc).__name__)
                            durable_json(path/'receipt.json', receipt, exclusive=True)
                            raise SemanticReject('production_semantic_reject_no_retry') from exc
                        receipt['classification'] = 'ACCEPTED'
                        if dynamic:
                            budget.record_acceptance(scope['slot_scope']['slot_id'],
                                payload_sha256=digest(payload), output_sha256=receipt['raw_sha256'])
                        durable_json(path/'receipt.json', receipt, exclusive=True)
                        return dict(batch=request['batch'], subjects=list(request['subjects']), output=output,
                            payload_sha256=digest(payload), raw_sha256=receipt['raw_sha256'],
                            **({'output_projection': deepcopy(request['output_projection'])}
                               if 'output_projection' in request else {}),
                            **({'wire_projection_sha256': request['wire_projection_sha256']}
                               if 'wire_projection_sha256' in request else {}))
            durable_json(path/'receipt.json', receipt, exclusive=True)
            if profile and transport_failure is not None:
                if isinstance(transport_failure, TimeoutError) and not isinstance(transport_failure, ModelTransportError):
                    raise ModelTransportError('RECONCILIATION_REQUIRED') from transport_failure
                raise transport_failure
        raise ModelTransportError('production_transport_form_budget_exhausted')

    @staticmethod
    def _isolated_result(session, stage, request, output, path, receipt, *, budget, slot_scope,
                         response_form_failure=False):
        from app.services.model_subject_partition import CONTRACT as PARTITION_CONTRACT, partition_omissions
        slot_id = slot_scope['slot_id']
        try:
            report = session.accept(stage, request, output, isolate_output=True,
                                    response_form_failure=response_form_failure)
        except Exception as exc:
            # Preserve the first exact input/owner/runtime failure. It remains
            # fatal; this receipt grants neither a retry nor a partial result.
            receipt.update(classification='VALIDATION_INTEGRITY_FAILURE',
                           error_type=type(exc).__name__, error=str(exc))
            durable_json(path/'receipt.json', receipt, exclusive=True)
            raise
        if report['requested_subjects'] != list(request['subjects']):
            raise ValueError('production_subject_validation_scope_drift')
        durable_json(path/'partition-validation.json', report, exclusive=True)
        result = dict(batch=request['batch'], subjects=list(request['subjects']), output=output,
            payload_sha256=request['payload_sha256'], raw_sha256=receipt['raw_sha256'],
            subject_validation_sha256=digest(report), response_form_failure=response_form_failure,
            **({'output_projection': deepcopy(request['output_projection'])}
               if 'output_projection' in request else {}),
            **({'wire_projection_sha256': request['wire_projection_sha256']}
               if 'wire_projection_sha256' in request else {}))
        if report['rejected']:
            attempt = budget.attempts[slot_id][-1]
            proof = dict(contract=PARTITION_CONTRACT, stage=stage, slot_id=slot_id,
                request_sha256=request['payload_sha256'], response_sha256=receipt['raw_sha256'],
                validation_receipt_sha256=digest(report), attempt_id=attempt['attempt_id'],
                attempts=attempt['ordinal'], prompt_sha256=attempt['prompt_sha256'],
                schema_sha256=attempt['schema_sha256'], requested_subjects=list(request['subjects']),
                accepted_subjects=report['accepted_subjects'], rejected=report['rejected'])
            durable_json(path/'subject-partition.json', proof, exclusive=True)
            receipt.update(classification='PARTIAL_OUTPUT' if report['accepted_subjects'] else 'REJECTED_OUTPUT',
                           subject_partition_sha256=digest(proof))
            # Persist evidence before settling the physical attempt in the two
            # existing ledgers. Any custody/accounting failure still aborts.
            durable_json(path/'receipt.json', receipt, exclusive=True)
            budget.record_subject_partition(slot_id, proof)
            omitted = partition_omissions(budget.plan, {slot_id: proof}, budget.bound, budget.attempts)
            session.apply_subject_partition(stage, request, proof, omitted)
            result['subject_partition'] = proof
        else:
            budget.record_acceptance(slot_id, payload_sha256=request['payload_sha256'],
                                     output_sha256=receipt['raw_sha256'])
            receipt['classification'] = 'ACCEPTED'
            durable_json(path/'receipt.json', receipt, exclusive=True)
        return result

    @staticmethod
    def _restore_row(session, stage, item, row, budget, slot_id):
        from app.services.model_subject_partition import partition_omissions
        if row.get('output_projection') != item.get('output_projection'):
            raise ValueError('production_upstream_output_projection_drift')
        if 'subject_validation_sha256' not in row:
            if slot_id in getattr(budget, 'subject_partitions', {}):
                raise ValueError('production_missing_subject_partition')
            session.accept(stage, item, row['output'])
            return
        report = session.accept(stage, item, row['output'], isolate_output=True,
                                response_form_failure=row.get('response_form_failure', False))
        if digest(report) != row['subject_validation_sha256']:
            raise ValueError('production_subject_validation_changed')
        proof = row.get('subject_partition')
        expected = getattr(budget, 'subject_partitions', {}).get(slot_id)
        if bool(report['rejected']) != bool(proof) or proof != expected:
            raise ValueError('production_subject_partition_changed')
        if proof is not None:
            if (proof['validation_receipt_sha256'] != digest(report)
                    or proof['response_sha256'] != row['raw_sha256']):
                raise ValueError('production_subject_partition_response_drift')
            omitted = partition_omissions(budget.plan, {slot_id: proof}, budget.bound, budget.attempts)
            session.apply_subject_partition(stage, item, proof, omitted)

    @staticmethod
    def _output_omissions(budget):
        from app.services.model_timeout_retry import timeout_omissions
        from app.services.model_subject_partition import partition_omissions
        omitted = timeout_omissions(budget.plan, budget.exhausted, budget.bound, budget.attempts,
            core_completed=getattr(budget, 'core_completed', None),
            deferred_not_attempted=getattr(budget, 'deferred_not_attempted', None),
            not_attempted=getattr(budget, 'not_attempted', None))
        partitioned = partition_omissions(budget.plan, getattr(budget, 'subject_partitions', {}),
                                          budget.bound, budget.attempts)
        if omitted.keys() & partitioned.keys():
            raise ValueError('production_conflicting_subject_omissions')
        return {**omitted, **partitioned}

    def _validate_stage_source(self, request):
        child = getattr(self, 'child', None)
        if child is not None:
            from app.services.research_no_send_run import PreparedResearchEnvelope

            expected = self.snapshot()
            if (request['snapshot'] != expected or request['snapshot_sha256'] != digest(expected)
                    or request['run_id'] != child.plan.cohort.run_id):
                raise ValueError('research_child_snapshot_binding_mismatch')
            return SimpleNamespace(production_envelope=PreparedResearchEnvelope.model_validate(
                expected['collection']['production_envelope']))
        collection = ProductionCollection.model_validate(request['snapshot']['collection'])
        policy = self.policies[request['run_id']]
        errors = validate_production_collection(collection, policy=policy, run_id=request['run_id'],
            attempt_id=collection.attempt_id, started_at=collection.started_at, now=self.clock.now())
        if errors or digest(request['snapshot']) != request['snapshot_sha256']:
            raise ValueError('production_source_revalidation_failed')
        self.sources.verify(collection)
        return collection

    def _new_session(self, request, directory):
        collection = self._validate_stage_source(request)
        child = getattr(self, 'child', None)
        if child is not None:
            cohort = child.plan.cohort
            private_context = None
            private_holder = getattr(self, 'exact_research_holder', None)
            if private_holder is not None:
                from app.services.exact_research_holder_review import build_context
                approved_scope = self.exact_research_scope
                if (child.include_summary or len(cohort.subjects) != 1
                        or approved_scope['ticker'] != cohort.subjects[0].ticker):
                    raise ValueError('personal_holder_requires_exact_approved_scope')
                private_context = build_context(*private_holder, ticker=approved_scope['ticker'],
                    completed_session=approved_scope['execution_window']['completed_session'],
                    analysis_as_of=approved_scope['analysis_as_of'])
            session_type = ProductionMonitoringSession
            if child.plan.topology == INTEGRATED:
                from app.services.integrated_monitoring_session import IntegratedMonitoringSession
                session_type = IntegratedMonitoringSession
            session = session_type(directory/'canonical', market=child.market,
                generation_id=cohort.run_id, source=request['snapshot']['collection']['monitoring_input'],
                source_generation_id=cohort.source_generation, frozen_cohort=cohort, cohort_source_owner=child.owner,
                model_plan=child.plan,
                compact_model_input=child.plan.batch_local_dependencies and (
                    child.include_summary or getattr(self, 'exact_research_compact', False)),
                economic_method_scenarios=True, personal_holder_context=private_context,
                **({'batch_local_dependencies':True} if child.plan.batch_local_dependencies else {}),
                **({'core_recovery_enabled':True} if child.plan.core_timeout_retry_mode else {}))
            resume = getattr(self, 'quality_resume', None)
            if resume is not None:
                if child.plan.topology != INTEGRATED:
                    raise ValueError('qc_resume_requires_integrated_session')
                from app.services.quality_comparison_resume import apply_verified_prompt_revisions
                apply_verified_prompt_revisions(session,resume)
            return session, collection
        source = collection.packet['monitoring_input']
        native_args = {}
        budget = getattr(self.model, 'call_budget', None)
        if budget is not None and budget.plan is not None:
            native_args.update(frozen_cohort=budget.plan.cohort, model_plan=budget.plan,
                              cohort_source_owner=self.model.cohort_source_owner)
            if budget.plan.core_timeout_retry_mode:
                native_args.update(batch_local_dependencies=True, core_recovery_enabled=True)
        if self._native_owner_parents:
            parent = self._native_owner_parents.get(request['run_id'])
            if parent is None:
                raise ValueError('native_parent_run_missing_no_legacy_fallback')
            scope = dict(run_id=request['run_id'], market=collection.market,
                generation_id=collection.production_envelope.generation_id,
                source_generation_id=source['source_generation_id'], snapshot_sha256=request['snapshot_sha256'])
            parent.verify_scope(**scope)
            native_args.update(authority_native_v2=True, native_owner_parent=parent, native_parent_scope=scope)
        session = ProductionMonitoringSession(directory/'canonical', market=collection.market,
            generation_id=collection.production_envelope.generation_id, source=source,
            source_generation_id=source['source_generation_id'], **native_args)
        return session, collection

    def _session(self, request, directory):
        session, collection = self._new_session(request, directory)
        self._restore_upstream(session, request)
        return session, collection

    def _restore_upstream(self, session, request):
        from app.services.research_artifact_budget import artifact_role
        for stage in STAGES[:STAGES.index(request['stage'])]:
            if stage not in {'MARKET', 'CORE', 'A', 'B'}:
                continue
            upstream = request['inputs'][stage]['output']
            rows = upstream['rows']
            with artifact_role('scratch'):
                captured = session.build(stage)
            if getattr(session,'batch_local_dependencies',False):
                from app.services.model_timeout_retry import timeout_omissions
                budget = self.model.call_budget
                if getattr(budget, 'split_core', False) and is_business(stage):
                    self._restore_core_recovery(session, upstream, captured, budget)
                    continue
                omitted = {t:r for t,r in self._output_omissions(budget).items()
                           if r['status'].startswith(stage + '_')}
                if upstream.get('unissued',{})!=omitted:
                    raise ValueError('production_upstream_timeout_binding')
                by_batch = {row['batch']:row for row in rows}
                if len(by_batch)!=len(rows):
                    raise ValueError('production_upstream_batch_duplicate')
                failures = []
                for item in captured:
                    sid = self._stage_slot(budget, stage, item).slot_id
                    if sid in budget.exhausted:
                        failures.append((item,{t:omitted[t] for t in item['subjects']}))
                        continue
                    row = by_batch.pop(item['batch'])
                    if (row['subjects']!=list(item['subjects']) or row['payload_sha256']!=digest(item['payload'])
                            or row.get('wire_projection_sha256') != item.get('wire_projection_sha256')
                            or row['raw_sha256']!=budget.accepted.get(sid)):
                        raise ValueError('production_upstream_payload_drift')
                    self._restore_row(session, stage, item, row, budget, sid)
                rejected_here = {t for t, r in session.unissued.items() if r['status'].startswith(stage + '_')}
                if by_batch or {t for _,om in failures for t in om} | rejected_here != set(omitted):
                    raise ValueError('production_upstream_batch_coverage')
                for item,om in failures:
                    session.mark_batch_timeout(stage,item,om, maximum_attempts=1 + retry_limit(budget.b2_retry_policy))
                continue
            if len(rows) != len(captured):
                raise ValueError('production_upstream_batch_coverage')
            for item, row in zip(captured, rows, strict=True):
                if (row['batch'] != item['batch'] or row['subjects'] != list(item['subjects'])
                        or row.get('output_projection') != item.get('output_projection')
                        or row.get('wire_projection_sha256') != item.get('wire_projection_sha256')
                        or row['payload_sha256'] != digest(item['payload'])):
                    raise ValueError('production_upstream_payload_drift')
                session.accept(stage, item, row['output'])

    @staticmethod
    def _stage_slot(budget, stage, item):
        if getattr(budget, 'split_core', False):
            return budget.request_slot(stage, item)
        matches = [slot for slot in budget.slots if slot.stage == stage
                   and slot.batch_id == (None if stage == 'MARKET' else item['batch'])
                   and slot.subjects == tuple(item['subjects'])]
        if len(matches) != 1:
            raise ValueError('production_stage_tail_slot_scope')
        return matches[0]

    def _restore_core_recovery(self, session, upstream, parents, budget):
        from app.services.model_timeout_retry import CORE_RECOVERY_NOT_ATTEMPTED, timeout_omissions
        from app.services.research_artifact_budget import artifact_role

        omitted = {ticker: row for ticker, row in self._output_omissions(budget).items()
            if row['status'] in CORE_RECOVERY_NOT_ATTEMPTED or row['status'].startswith('CORE_')}
        rows = {row['batch']: row for row in upstream['rows']}
        if (len(rows) != len(upstream['rows']) or upstream.get('core_completed', {}) != budget.core_completed
                or upstream.get('unissued', {}) != omitted):
            raise ValueError('production_core_restored_closure_drift')

        def restore(item, slot):
            row = rows.pop(item['batch'])
            if (row['subjects'] != list(item['subjects']) or row['payload_sha256'] != digest(item['payload'])
                    or row.get('wire_projection_sha256') != item.get('wire_projection_sha256')
                    or row['raw_sha256'] != budget.accepted[slot.slot_id]):
                raise ValueError('production_core_recovery_restored_wire_drift')
            self._restore_row(session, 'CORE', item, row, budget, slot.slot_id)

        failed = []
        for parent in parents:
            slot = self._stage_slot(budget, 'CORE', parent)
            if slot.slot_id in budget.core_completed:
                failed.append((parent, slot))
            elif slot.slot_id in getattr(budget, 'not_attempted', {}):
                session.mark_batch_timeout('CORE', parent, {t: omitted[t] for t in parent['subjects']},
                    maximum_attempts=1 + retry_limit(budget.b2_retry_policy))
            else:
                restore(parent, slot)
        for parent, slot in failed:
            completion = budget.core_completed[slot.slot_id]
            children = [child for child in budget.plan.core_recovery_slots if child.retry_of_slot == slot.slot_id]
            for child in children:
                ticker, = child.subjects
                if completion[ticker]['status'] in CORE_RECOVERY_NOT_ATTEMPTED:
                    continue
                with artifact_role('scratch'):
                    item = session.build_core_recovery(parent, child_batch_id=child.batch_id, ticker=ticker)
                if completion[ticker]['status'] == 'ACCEPTED' or child.slot_id in getattr(budget, 'subject_partitions', {}):
                    restore(item, child)
                elif budget.bound[child.slot_id]['payload_sha256'] != digest(item['payload']):
                    raise ValueError('production_core_recovery_restored_failed_wire_drift')
            session.mark_core_recovery(parent, completion)
        if rows:
            raise ValueError('production_core_recovery_restored_extra_rows')

    async def _run_core_recovery(self, session, parents, budget, directory):
        core_stage = business_stage(budget.b2_retry_policy)
        from app.services.model_timeout_retry import retry_limit
        if retry_limit(getattr(budget, 'b2_retry_policy', None)) == 2:
            return await self._run_core_recovery_v2(session, parents, budget, directory)
        from app.services.production_model_transport import CoreRecoveryDeadlineBeforeDispatch
        from app.services.research_artifact_budget import artifact_role
        from app.services.research_no_send_run import core_recovery_has_time

        rows, parents_to_recover, recovery = [], [], {}

        def proved_timeout(error, slot):
            proof = getattr(error, 'confirmed_timeout', None)
            return (proof is not None and getattr(error, 'slot_id', None) == slot.slot_id
                    and budget.timeouts.get(slot.slot_id) == [proof])

        async def invoke(item):
            return await self._invoke(session, core_stage, item, directory / f"model-{item['batch']}")

        for parent in parents:
            slot = self._stage_slot(budget, core_stage, parent)
            try:
                rows.append(await invoke(parent))
            except ModelTransportError as exc:
                if not proved_timeout(exc, slot) or getattr(exc, 'deferred_retry_pending', False) is not True:
                    raise
                parents_to_recover.append((slot, parent))
        for slot, parent in parents_to_recover:
            skipped, subjects = {}, {}
            children = [child for child in budget.plan.core_recovery_slots if child.retry_of_slot == slot.slot_id]
            for child in children:
                ticker, = child.subjects
                if not budget.can_consume_core_recovery():
                    skipped[child.slot_id] = 'NOT_ATTEMPTED_BUDGET'
                    continue
                if not core_recovery_has_time():
                    skipped[child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                    continue
                with artifact_role('scratch'):
                    item = session.build_core_recovery(parent, child_batch_id=child.batch_id, ticker=ticker)
                if not core_recovery_has_time():
                    skipped[child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                    continue
                try:
                    rows.append(await invoke(item))
                except CoreRecoveryDeadlineBeforeDispatch:
                    skipped[child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                    continue
                except ModelTransportError as exc:
                    if not proved_timeout(exc, child) or getattr(exc, 'deferred_retry_pending', True):
                        raise
                attempt, = budget.attempts[child.slot_id]
                bound = budget.bound[child.slot_id]
                subjects[ticker] = dict(child_invocation_id=attempt['attempt_id'],
                    child_prompt_sha256=attempt['prompt_sha256'], child_schema_sha256=attempt['schema_sha256'],
                    child_payload_sha256=bound['payload_sha256'], parent=bound['core_recovery'],
                    source_generation=bound['source_generation'], cohort_sha256=bound['cohort_sha256'],
                    market_output_sha256=bound['dependency_outputs'],
                    model_profile=bound['execution_profile'])
                receipt_path = directory / f"model-{child.batch_id}" / 'attempt-1' / 'receipt.json'
                observation = json.loads(receipt_path.read_bytes()).get('execution_observation') or {}
                subjects[ticker].update(cleanup=observation.get('worker_group_cleanup_status'),
                    elapsed_seconds=observation.get('elapsed_seconds'), remote_completion_and_billing='UNOBSERVED')
            completion = budget.close_core_recovery(slot.slot_id, skipped)
            session.mark_core_recovery(parent, completion)
            recovery[slot.slot_id] = dict(parent_status='TIMED_OUT_REPLACED_BY_CHILDREN',
                parent_timeout=budget.timeouts[slot.slot_id][0], plan_sha256=budget.plan.sha256,
                subjects={ticker: dict(row, **subjects.get(ticker, {})) for ticker, row in completion.items()})
        if recovery:
            durable_json(directory/'core-recovery.json', dict(contract='core-singleton-recovery-v1',
                generation_id=session.gen, parents=recovery), exclusive=True)
        return rows

    async def _run_core_recovery_v2(self, session, parents, budget, directory):
        core_stage = business_stage(budget.b2_retry_policy)
        """Freeze parent input; split once; retry only timed-out children in FIFO order."""
        from app.services.production_model_transport import CoreRecoveryDeadlineBeforeDispatch
        from app.services.research_artifact_budget import artifact_role
        from app.services.research_no_send_run import core_recovery_has_time

        rows, failed, work, pending = [], [], [], []
        skipped, observations = {}, {}

        def proved_timeout(error, slot):
            proof = getattr(error, 'confirmed_timeout', None)
            return (proof is not None and getattr(error, 'slot_id', None) == slot.slot_id
                    and budget.timeouts.get(slot.slot_id, [None])[-1] == proof)

        async def invoke(item, retry=False):
            return await self._invoke(session, core_stage, item, directory / f"model-{item['batch']}",
                                      deferred_retry=retry)

        for parent in parents:
            slot = self._stage_slot(budget, core_stage, parent)
            try:
                rows.append(await invoke(parent))
            except CoreRecoveryDeadlineBeforeDispatch:
                budget.close_unstarted_slot(slot.slot_id, 'NOT_ATTEMPTED_DEADLINE')
                from app.services.model_timeout_retry import timeout_omissions
                omitted = timeout_omissions(budget.plan, budget.exhausted, budget.bound, budget.attempts,
                    core_completed=budget.core_completed, not_attempted=budget.not_attempted,
                    deferred_not_attempted=budget.deferred_not_attempted)
                session.mark_batch_timeout(core_stage, parent, {t: omitted[t] for t in parent['subjects']},
                    maximum_attempts=3)
            except ModelTransportError as exc:
                if not proved_timeout(exc, slot) or getattr(exc, 'deferred_retry_pending', False) is not True:
                    raise
                failed.append((slot, parent))
                skipped[slot.slot_id] = {}

        for slot, parent in failed:
            for child in budget.plan.core_recovery_slots:
                if child.retry_of_slot != slot.slot_id:
                    continue
                ticker, = child.subjects
                if not budget.can_consume_core_recovery():
                    skipped[slot.slot_id][child.slot_id] = 'NOT_ATTEMPTED_BUDGET'
                    continue
                if not core_recovery_has_time():
                    skipped[slot.slot_id][child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                    continue
                with artifact_role('scratch'):
                    item = session.build_core_recovery(parent, child_batch_id=child.batch_id, ticker=ticker)
                work.append((slot, child, item))
                try:
                    rows.append(await invoke(item))
                except CoreRecoveryDeadlineBeforeDispatch:
                    skipped[slot.slot_id][child.slot_id] = 'NOT_ATTEMPTED_DEADLINE'
                except ModelTransportError as exc:
                    if not proved_timeout(exc, child):
                        raise
                    if getattr(exc, 'deferred_retry_pending', False):
                        pending.append((slot, child, item))
                    else:
                        raise ValueError('core_singleton_first_retry_unavailable') from exc

        for slot, child, item in pending:
            reason = ('NOT_ATTEMPTED_BUDGET' if not budget.can_consume_core_recovery() else
                      'NOT_ATTEMPTED_DEADLINE' if not core_recovery_has_time() else None)
            if reason:
                skipped[slot.slot_id][child.slot_id] = 'RETRY_' + reason
                continue
            try:
                rows.append(await invoke(item, True))
            except CoreRecoveryDeadlineBeforeDispatch:
                skipped[slot.slot_id][child.slot_id] = 'RETRY_NOT_ATTEMPTED_DEADLINE'
            except ModelTransportError as exc:
                if not proved_timeout(exc, child) or getattr(exc, 'deferred_retry_pending', True):
                    raise

        for slot, child, item in work:
            attempts = budget.attempts.get(child.slot_id, ())
            if not attempts:
                continue
            bound = budget.bound[child.slot_id]
            observations[child.slot_id] = dict(
                child_invocations=[dict(attempt, subject_attempt_ordinal=attempt['ordinal'] + 1)
                                   for attempt in attempts],
                child_payload_sha256=bound['payload_sha256'], parent=bound['core_recovery'],
                source_generation=bound['source_generation'], cohort_sha256=bound['cohort_sha256'],
                market_output_sha256=bound['dependency_outputs'], model_profile=bound['execution_profile'])
        recovery = {}
        for slot, parent in failed:
            completion = budget.close_core_recovery(slot.slot_id, skipped[slot.slot_id])
            session.mark_core_recovery(parent, completion)
            recovery[slot.slot_id] = dict(parent_status='TIMED_OUT_REPLACED_BY_CHILDREN',
                parent_timeout=budget.timeouts[slot.slot_id][0], plan_sha256=budget.plan.sha256,
                subjects={ticker: dict(row, **observations.get(row['slot_id'], {}))
                          for ticker, row in completion.items()})
        if recovery:
            durable_json(directory/'core-recovery.json', dict(contract='core-singleton-recovery-v2',
                generation_id=session.gen, parents=recovery), exclusive=True)
        return rows

    def _render_market(self, session):
        return market_message(session)

    def _final_stage_messages(self, request, session, collection, budget, tail):
        from app.services.model_timeout_retry import B2_OUTPUT_OMISSION_STATUSES, verify_tail_coverage

        stage = request['stage']
        b2 = request['inputs']['B2']['output']
        b2_rows = b2['rows']
        subjects = collection.production_envelope.subjects
        omitted = b2.get('unissued',{})
        limits = session.limitation_subjects-set(omitted) if tail else session.limitation_subjects
        decisions = {ticker:digest(session.limitation_decision(ticker)) for ticker in sorted(limits)}
        if b2.get('limitation_decisions',{}) != decisions or (limits and stage == 'DELIVER'):
            raise ValueError('production_limitation_no_send_decision_binding')
        if omitted and (stage not in {'VALIDATE','RENDER'} or not getattr(budget,'retry_enabled',False)):
            raise ValueError('production_partial_b2_no_send_required')
        if tail:
            verify_tail_coverage(b2, budget.plan, exhausted=budget.exhausted, bound=budget.bound,
                attempts=budget.attempts, semantic_rejected=getattr(budget, 'semantic_rejected', {}),
                format_rejected=getattr(budget, 'format_rejected', {}),
                core_completed=getattr(budget, 'core_completed', None),
                deferred_not_attempted=getattr(budget, 'deferred_not_attempted', None),
                not_attempted=getattr(budget, 'not_attempted', None),
                subject_partitions=getattr(budget, 'subject_partitions', None))
            if {t:r for t,r in omitted.items()
                    if r['status'] not in {'B2_UNISSUED_TIMEOUT', 'B2_NOT_ATTEMPTED_DEADLINE', 'B2_NOT_ATTEMPTED_BUDGET', *B2_OUTPUT_OMISSION_STATUSES}} != session.unissued:
                raise ValueError('production_stage_tail_restored_omission_drift')
        elif omitted:
            from app.services.model_timeout_retry import verify_b2_coverage

            verify_b2_coverage(b2, subjects=tuple(t for t in subjects if t not in limits),
                slots=budget.slots, exhausted=budget.exhausted,
                bound=budget.bound, attempts=budget.attempts)
        elif set(b2_rows) != set(subjects) - limits:
            raise ValueError('production_b2_complete_current_cohort_required')
        if stage == 'DELIVER':
            return None
        scope = dict(execution_profile=self.execution_profile) if self.execution_profile else {}
        from app.services.production_message_renderer import limitation_message
        child_binding = getattr(self,'child_binding',{})
        include_summary = child_binding.get('include_summary') is True
        private_holder = getattr(self, 'exact_research_holder', None)
        if private_holder is not None and (include_summary or len(subjects) != 1):
            raise ValueError('research_holder_exact_subject_only')
        messages = [self._render_market(session)] + [
            (limitation_message(session,t,include_summary=True) if include_summary else limitation_message(session,t))
            if t in limits else stock_message(session,t,b2_rows[t],**scope,
                **({'include_summary':True} if include_summary else {}),
                **({'private_holder':private_holder} if private_holder is not None else {}))
            for t in subjects if t not in omitted]
        if include_summary:
            from app.services.monitoring_summary import REGULAR_ACTION_SUMMARY, REGULAR_ACTION_SUMMARIES, summary_message, telegram_message_parts
            completed = session.projected[session.market]['packet']['market_context']['session']['latest_completed_regular_session_date']
            presentation = child_binding.get('summary_presentation_version')
            regular_context = None
            if presentation in REGULAR_ACTION_SUMMARIES:
                from app.services.preopen_roster import roster_projection
                from app.services.regular_summary_presentation import project_regular_summary

                roster = roster_projection(request['snapshot'], request['snapshot_sha256'])
                regular_context = project_regular_summary(market=session.market, generation=session.gen,
                    subjects=subjects, roster=roster, market_decision=session.markets[session.market],
                    cores=session.cores, decisions=session.brows, b2_rows=b2_rows,
                    **({'presentation_version': presentation} if presentation != REGULAR_ACTION_SUMMARY else {}))
            summary = summary_message(market=session.market, generation=session.gen,
                subjects=subjects, messages=messages[1:], omitted=omitted,
                completed=completed, cutoff=child_binding['cutoff'], market_message=messages[0],
                presentation_version=presentation, regular_context=regular_context)
            messages.insert(1,summary)
            for message in messages:
                message['telegram_parts'] = telegram_message_parts(message)
        for message in messages:
            message['snapshot_sha256'] = request['snapshot_sha256']
            if self.execution_profile:
                message['NO_SEND'] = True
        output = dict(messages=messages, generation_id=session.gen, finality_claim='NOT_CLAIMED') if stage == 'RENDER' else dict(
            status='PASS', message_count=len(messages), content_sha256=digest(messages), generation_id=session.gen)
        if session.limitation_subjects:
            from app.services.model_execution_plan import verify_mixed_render

            receipts = {m['message_id']: dict(plan_sha256=m['plan_sha256'], content_sha256=digest(m['text']),
                decision_sha256=m['limitation_decision_sha256']) for m in messages if m['message_id'] in limits}
            if {t:r['decision_sha256'] for t,r in receipts.items()} != decisions:
                raise ValueError('production_render_limitation_decision_drift')
            verify_mixed_render(budget.plan, messages, receipts, omitted=omitted,
                include_summary=include_summary)
            output['limitation_receipts'] = receipts
        if stage == 'VALIDATE' and include_summary:
            output['prepared_messages'] = messages
        return output

    def _bundle_binding(self, request, validate_pin):
        binding = self.child_binding
        omitted = request['inputs']['B2']['output'].get('unissued', {})
        return dict(contract='prepared-final-messages-v1', run_id=request['run_id'],
            generation_id=binding['run_id'], source_generation_id=binding['source_generation'],
            market=binding['market'], snapshot_sha256=request['snapshot_sha256'],
            validate_request_sha256=validate_pin, render_options=dict(include_summary=True,
                no_send=bool(self.execution_profile), profile=self.execution_profile.contract,
                retained_kr_ecos_sha256=digest(getattr(self, '_retained_kr_ecos_body', None)),
                **({'summary_presentation_version': binding['summary_presentation_version']}
                   if 'summary_presentation_version' in binding else {})),
            ordered_message_ids=[i for i in binding['message_ids'] if i not in omitted],
            omissions=deepcopy(omitted), limitation_decisions=deepcopy(
                request['inputs']['B2']['output'].get('limitation_decisions', {})))

    def _regular_finalization(self, request, directory, probe, budget, tail):
        if request['stage'] == 'VALIDATE':
            session, collection = self._new_session(request, directory)

            def prepare():
                self._restore_upstream(session, request)
                return self._final_stage_messages(request, session, collection, budget, tail)

            validated = session._validated_local_result(request, prepare)
            bundle = dict(**self._bundle_binding(request, probe.request_sha256),
                messages=validated.pop('prepared_messages'), content_sha256=validated['content_sha256'],
                limitation_receipts=deepcopy(validated.get('limitation_receipts', {})))
            validated['prepared_bundle'] = bundle
            # A RENDER may consume only the exact result accepted by this live run.
            self._validated_render_sha256 = digest(validated)
            return validated

        from app.services.model_execution_plan import verify_mixed_render
        from app.services.monitoring_summary import telegram_message_parts, verify_summary_message

        collection = self._validate_stage_source(request)
        prior = request['inputs']['VALIDATE']
        validate_request = dict(request, stage='VALIDATE', inputs={
            k: v for k, v in request['inputs'].items() if k != 'VALIDATE'})
        validate_pin = digest(validate_request)
        validated = prior['output']
        if (prior['request_sha256'] != validate_pin or prior['stage'] != 'VALIDATE'
                or digest(validated) != getattr(self, '_validated_render_sha256', None)):
            raise ValueError('render_prepared_validation_drift')
        bundle = validated['prepared_bundle']
        binding = self._bundle_binding(request, validate_pin)
        messages = bundle['messages']
        receipts = validated.get('limitation_receipts', {})
        content = digest(messages)
        if (bundle != dict(**binding, messages=messages, content_sha256=content,
                           limitation_receipts=receipts)
                or validated['status'] != 'PASS' or validated['generation_id'] != binding['generation_id']
                or validated['content_sha256'] != content or validated['message_count'] != len(messages)
                or [m['message_id'] for m in messages] != binding['ordered_message_ids']
                or any(m.get('NO_SEND') is not True or m.get('generation_id') != binding['generation_id']
                       or m.get('snapshot_sha256') != binding['snapshot_sha256'] or not m.get('text')
                       or m.get('telegram_parts') != telegram_message_parts(m) for m in messages)):
            raise ValueError('render_prepared_bundle_drift')
        subjects = collection.production_envelope.subjects
        source = request['snapshot']['collection']['monitoring_input']
        completed = source['markets'][binding['market']]['packet']['market_context']['session']['latest_completed_regular_session_date']
        verify_summary_message(messages=messages, market=binding['market'], subjects=subjects,
            omitted=binding['omissions'], expected_cutoff=self.child_binding['cutoff'],
            expected_generation=binding['generation_id'], expected_completed=completed,
            expected_presentation=self.child_binding.get('summary_presentation_version'))
        if tail:
            from app.services.model_timeout_retry import verify_tail_coverage
            verify_tail_coverage(request['inputs']['B2']['output'], budget.plan, exhausted=budget.exhausted,
                bound=budget.bound, attempts=budget.attempts, semantic_rejected=getattr(budget, 'semantic_rejected', {}),
                format_rejected=getattr(budget, 'format_rejected', {}),
                core_completed=getattr(budget, 'core_completed', None),
                deferred_not_attempted=getattr(budget, 'deferred_not_attempted', None),
                not_attempted=getattr(budget, 'not_attempted', None),
                subject_partitions=getattr(budget, 'subject_partitions', None))
        verify_mixed_render(budget.plan, messages, receipts, omitted=binding['omissions'], include_summary=True)
        result = dict(messages=deepcopy(messages), generation_id=binding['generation_id'], finality_claim='NOT_CLAIMED')
        if 'limitation_receipts' in validated:
            result['limitation_receipts'] = deepcopy(receipts)
        return result

    async def stage(self, request, directory):
        reject_test_only_production(request)
        if request_topology(request) == INTEGRATED:
            from app.services.integrated_runtime import stage as integrated_stage
            return await integrated_stage(self, request, directory)
        if self.execution_profile is not None and request['stage'] == 'DELIVER':
            raise ValueError('sol_high_no_send_delivery_forbidden')
        if self._native_owner_parents:
            raise ValueError('offline_native_parent_not_canonical_batch_migration')
        if request['contract'] != CONTRACT:
            raise ValueError('production_runtime_v2_required')
        probe = StageResultV2(run_id=request['run_id'], generation_id=request['snapshot']['collection']['production_envelope']['generation_id'],
            snapshot_sha256=request['snapshot_sha256'], request_sha256=digest(request), stage=request['stage'], status='PASS', output={})
        validate_stage_v2(probe, request)
        stage = request['stage']
        from app.services.model_timeout_retry import (
            B2_OUTPUT_OMISSION_STATUSES, b2_output_omissions, stage_tail_retry, timeout_omissions,
        )
        budget = getattr(self.model,'call_budget',None)
        tail = stage_tail_retry(getattr(budget,'b2_retry_policy',None))
        regular_summary = getattr(self, 'child_binding', {}).get('include_summary') is True
        if (stage == 'RENDER' and not regular_summary
                and 'prepared_bundle' in request['inputs']['VALIDATE']['output']):
            raise ValueError('render_prepared_options_changed')
        if regular_summary and stage in ('VALIDATE', 'RENDER'):
            output = self._regular_finalization(request, directory, probe, budget, tail)
            result = probe.model_copy(update={'output': output})
            validate_stage_v2(result, request)
            return result
        session, collection = self._session(request, directory)
        if stage in {'MARKET', 'CORE', 'A', 'B'}:
            from app.services.research_artifact_budget import artifact_role
            rows = []
            with artifact_role('scratch'):
                items = session.build(stage)
            unissued = {}
            if tail and stage!='MARKET':
                if stage == 'CORE' and getattr(budget, 'split_core', False):
                    rows = await self._run_core_recovery(session, items, budget, directory)
                    unissued = deepcopy(session.unissued)
                else:
                    scheduled = [(self._stage_slot(budget, stage, item).slot_id, item) for item in items]

                    async def issue(item,retry):
                        return await self._invoke(session,stage,item,directory/('model-'+str(item['batch'])),
                            deferred_retry=retry)

                    accepted = await execute_stage_tail(scheduled,issue,budget=budget)
                    rows = [accepted[s] for s,_ in scheduled if s in accepted]
                    unissued = {t:r for t,r in self._output_omissions(budget).items()
                                if r['status'].startswith(stage + '_')}
                    for slot,item in scheduled:
                        if slot in budget.exhausted:
                            session.mark_batch_timeout(stage,item,{t:unissued[t] for t in item['subjects']},
                                maximum_attempts=1 + retry_limit(budget.b2_retry_policy))
            else:
                for item in items:
                    if stage == 'MARKET' and getattr(budget, 'market_origin', None) is not None:
                        rows.append(budget.inherit_market(session=session, item=item, snapshot=request['snapshot']))
                    else:
                        rows.append(await self._invoke(session, stage, item, directory/('model-'+str(item['batch']))))
            output = dict(rows=rows, generation_id=session.gen)
            if stage == 'CORE' and getattr(budget, 'core_completed', None):
                output['core_completed'] = deepcopy(budget.core_completed)
            if stage in ('A', 'B') and getattr(budget, 'core_completed', None):
                consumers = [dict(slot_id=slot_id, actual_subjects=scope['subjects'],
                                  dependency_outputs=scope['dependency_outputs'])
                             for slot_id, scope in budget.bound.items() if scope['stage'] == stage]
                durable_json(directory/'core-recovery-consumers.json', dict(stage=stage, consumers=consumers,
                    plan_sha256=budget.plan.sha256), exclusive=True)
            if unissued:
                output['unissued'] = unissued
        elif stage == 'B2':
            rows, unissued = {}, {}
            upstream_omitted = session.unissued if tail else {}
            limited = session.limitation_subjects-set(upstream_omitted)
            ordinary = session.ordinary_subjects()
            if set(ordinary) | limited | set(upstream_omitted) != set(collection.production_envelope.subjects) or (
                    limited and self.execution_profile is None):
                raise ValueError('production_b2_verified_cohort_partition_required')
            decisions = {ticker:digest(session.limitation_decision(ticker)) for ticker in sorted(limited)}
            calls, render_contexts, unavailable_contexts = {}, {}, {}
            retain = regular_summary and tail
            pass_b_stage_pin = digest(request['inputs']['B']) if retain else None

            def prepare(ticker):
                item = session.b2_request(ticker)
                reject_test_only_production(item)
                binding = dict(generation_id=session.gen, source_generation_id=session.source_gen,
                    source_envelope_sha256=digest(collection.production_envelope.model_dump(mode='json')),
                    owner_sha256=digest(session.fresh_stocks[ticker]), core_sha256=digest(session.cores[ticker]),
                    pass_a_sha256=digest(session.arows[ticker]), pass_b_sha256=digest(session.brows[ticker]))
                auth = authorize_b2(item, **binding, execution_profile=self.execution_profile)
                budget = getattr(self.model, 'call_budget', None)
                b2_scope = None
                if budget is not None and budget.plan is not None:
                    payload = canonical_b2.provider_payload(item, expected_request_sha256=auth.request_sha256)
                    b2_scope = budget.bind_stage('B2', dict(market=session.market, batch=None, subjects=[ticker],
                        execution_generation_id=session.gen, source_generation_id=session.source_gen,
                        payload=payload, payload_sha256=auth.request_sha256,
                        original_authorization_sha256=digest(auth.model_dump(mode='json'))))
                if retain and b2_scope is not None:
                    from app.services.stock_render_context import persist_render_context
                    try:
                        render_contexts[ticker] = persist_render_context(directory, session, ticker,
                            request=item, authorization=auth, slot_id=b2_scope['slot_id'],
                            snapshot_sha256=request['snapshot_sha256'], pass_b_stage_sha256=pass_b_stage_pin,
                            cutoff=self.child_binding['cutoff'], completed=session.projected[session.market][
                                'packet']['market_context']['session']['latest_completed_regular_session_date'])
                    except (ValueError, KeyError, OSError, TypeError, AttributeError):
                        unavailable_contexts[ticker] = 'BASE_RENDER_INPUT_UNAVAILABLE'
                return item,auth,binding,b2_scope
            async def issue(ticker,retry=False):
                if not retry:
                    calls[ticker] = prepare(ticker)
                item,auth,binding,b2_scope = calls[ticker]
                try:
                    result = await execute_b2(item,auth,current_binding=binding,transport=self.model,directory=directory/ticker,
                        **({'isolate_output':True} if tail else {}),
                        **({'deferred_retry':True} if retry else {}))
                except B2OutputReject as exc:
                    if not tail or b2_scope is None:
                        raise
                    evidence = verify_b2_output_rejection(directory/ticker, ordinal=exc.ordinal,
                        classification=exc.classification,
                        expected_request=item, expected_authorization=auth, expected_ticker=ticker)
                    budget.record_b2_rejection(b2_scope['slot_id'], evidence,
                        format_failure=exc.classification != 'SEMANTIC_REJECT')
                    raise
                if b2_scope is not None:
                    budget.record_acceptance(b2_scope['slot_id'],payload_sha256=auth.request_sha256,
                                             output_sha256=result['attempts'][-1]['raw_sha256'])
                return dict(authorization=auth.model_dump(mode='json'),result=result)
            if tail:
                scheduled = [(s.slot_id,s.subjects[0]) for s in budget.slots
                             if s.stage=='B2' and s.subjects[0] in ordinary]
                if {t for _,t in scheduled}!=set(ordinary):
                    raise ValueError('production_stage_tail_b2_scope')
                accepted = await execute_stage_tail(scheduled,issue,budget=budget,allow_b2_output_rejection=True)
                rows = {t:accepted[s] for s,t in scheduled if s in accepted}
                unissued = self._output_omissions(budget)
                if {t:r for t,r in unissued.items() if r['status'] not in {'B2_UNISSUED_TIMEOUT', 'B2_NOT_ATTEMPTED_DEADLINE', 'B2_NOT_ATTEMPTED_BUDGET'}}!=upstream_omitted:
                    raise ValueError('production_stage_tail_upstream_omission_drift')
                rejected = b2_output_omissions(budget.plan, budget.semantic_rejected, budget.format_rejected,
                    budget.bound, budget.attempts)
                if (unissued.keys() | rows.keys()) & rejected.keys():
                    raise ValueError('production_stage_tail_b2_semantic_coverage_overlap')
                unissued.update(rejected)
                for ticker,omission in unissued.items():
                    if omission['status'] in {'B2_UNISSUED_TIMEOUT', 'B2_NOT_ATTEMPTED_DEADLINE', 'B2_NOT_ATTEMPTED_BUDGET', *B2_OUTPUT_OMISSION_STATUSES}:
                        durable_json(directory/ticker/'unissued.json',omission,exclusive=True)
            else:
                for ticker in ordinary:
                    try:
                        rows[ticker] = await issue(ticker)
                    except ModelTransportError as exc:
                        item,auth,binding,b2_scope = calls[ticker]
                        if (b2_scope is None or not getattr(budget,'retry_enabled',False)
                                or not getattr(exc,'confirmed_timeout',None) or exc.slot_id != b2_scope['slot_id']
                                or exc.slot_id not in budget.exhausted):
                            raise
                        omission = dict(status='B2_UNISSUED_TIMEOUT', slot_id=exc.slot_id,
                            request_sha256=auth.request_sha256, attempts=len(budget.attempts[exc.slot_id]))
                        durable_json(directory/ticker/'unissued.json',omission,exclusive=True)
                        unissued[ticker] = omission
            output = dict(rows=rows, generation_id=session.gen)
            if retain:
                from app.services.stock_render_context import finalize_render_index
                if unavailable_contexts:
                    output['render_context_unavailable'] = unavailable_contexts
                try:
                    output['retained_context_index_sha256'] = finalize_render_index(directory, render_contexts,
                        unissued, snapshot_sha256=request['snapshot_sha256'], pass_b_stage_sha256=pass_b_stage_pin)
                except (OSError, ValueError):
                    output['retained_context_status'] = 'UNAVAILABLE'
            if session.limitation_subjects:
                output['limitation_decisions'] = decisions
            if unissued:
                output['unissued'] = unissued
        else:
            output = self._final_stage_messages(request, session, collection, budget, tail)
            if stage == 'DELIVER':
                messages = request['inputs']['RENDER']['output']['messages']
                if digest(messages) != request['inputs']['VALIDATE']['output']['content_sha256']:
                    raise ValueError('production_render_content_changed')
                output = await self.delivery.deliver(run_id=request['run_id'], generation_id=session.gen, messages=messages)
        result = probe.model_copy(update={'output': output})
        validate_stage_v2(result, request)
        return result

    async def notify_failure(self, payload):
        if self.execution_profile is not None:
            raise ValueError('sol_high_no_send_delivery_forbidden')
        message = dict(message_id='OPERATIONAL_FAILURE', generation_id=payload['run_id'],
            text='[MONITORING OPERATIONAL FAILURE]\n'+json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return await self.delivery.deliver(run_id=payload['run_id'], generation_id=payload['run_id'], messages=[message])
