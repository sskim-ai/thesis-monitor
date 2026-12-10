"""Current-cycle session delegating domain work to the accepted canonical owners.

Legacy controller construction, dispatch, resume and historical-file verification
are deliberately not inherited. Only named domain builder/validator methods are
used, with this session owning their input/output filesystem and dispatch.
"""
import asyncio
from contextvars import ContextVar
from copy import deepcopy
import inspect
from threading import get_ident
import json
from pathlib import Path
from types import SimpleNamespace

from app.services.provider_valuation_calibration_context import require_direction_isolation
from app.services.model_input_projection import project_context, projection_prompt, projection_receipt
from app.services import core_business_facets_wire as core_wire
from app.services.unavailable_price_valuation import shadow_request_context
from app.services.unified_run_artifacts import durable_bytes, durable_json
from app.services.unified_snapshot_contract import digest
from app.services.unified_stock_acquisition import UNIVERSE
from app.services import canonical_monitoring_domain as domain
from app.services import new_buyer_input_owner as b1
from app.services import new_buyer_request_owner as b2

_finalization_read = ContextVar("regular_validate_source_read", default=None)

STAGE_NAMES = {"MARKET": "market", "CORE": "core", "A": "pass-a", "B": "pass-b"}


def frozen_context_prompt(stage_name, prompt, context):
    # Wire whitespace is not analytical evidence. All production stages use
    # the same compact JSON representation without changing the context.
    encoded = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return prompt + "\nFROZEN_CONTEXT:\n" + encoded + "\n"


def model_wire_context(stage_name, context):
    """Reference exact ordered copies of the B evidence IDs on the wire only."""
    if stage_name != "pass-b":
        return context
    projected = dict(context)
    for ticker, row in context.items():
        native = row.get("native_technical_context") or {}
        if native.get("comparison_version") == 1:
            binding = row.get("source_evidence_binding", {})
            ids = [item["ref_id"] for item in row.get("decision_evidence", ())]
            fields = ("emitted_ref_ids", "ordered_retained_refs")
            if ids and all(binding.get(key) == ids for key in fields):
                aliases = {key: {"same_ordered_values_as": "decision_evidence[].ref_id"} for key in fields}
                projected[ticker] = dict(row, source_evidence_binding={**binding, **aliases})
        # The extra path is B2 analysis context, not an expansion of the B batch.
        periods = native.get('periods', {})
        if any('recent_path' in period for period in periods.values()):
            projected[ticker] = dict(projected[ticker], native_technical_context=dict(native,
                periods={tf:{k:v for k,v in period.items() if k != 'recent_path'}
                         for tf,period in periods.items()}))
    return projected


def verify_model_input_files(path, request, schema):
    """Read a recorded batch by its frozen projector, or by the legacy identity rule."""
    from app.services.research_artifact_budget import plain_path

    def read(name):
        return json.loads(plain_path(path / name).read_bytes())

    full = read('subject-context.json')
    if 'wire_projection_sha256' not in request:
        if full != request['payload']['input']:
            raise ValueError('production_legacy_model_input_drift')
        return full
    payload = request['payload']
    receipt = read('wire-projection.json')
    if (digest(receipt) != request['wire_projection_sha256']
            or read('wire-context.json') != payload['input']
            or receipt != projection_receipt(request['stage'], request['subjects'], full, payload,
                                             validation_schema=schema)):
        raise ValueError('production_model_wire_projection_drift')
    return full


class ProductionMonitoringSession:
    CORE_STAGE = 'CORE'
    POLICY = domain.c.policy
    DETAILED_PRESENTATION = True
    TYPED_PRESENTATION = False
    # Fresh production contexts only; old canonical reconstruction defaults off.
    CURRENT_DENOMINATOR_DIAGNOSTICS = True
    partition = domain.CanonicalMonitoringDomain.partition
    chain = domain.CanonicalMonitoringDomain.chain
    limit_context = domain.CanonicalMonitoringDomain.limit_context
    args = domain.CanonicalMonitoringDomain.args
    validate_limits = domain.CanonicalMonitoringDomain.validate_limits
    before_a = domain.CanonicalMonitoringDomain.before_a
    before_b = domain.CanonicalMonitoringDomain.before_b

    def __init__(self, root, *, market, generation_id, source, source_generation_id=None,
                 authority_native_v2=False, native_owner_parent=None, native_parent_scope=None,
                 manual_native_v1=False, manual_source_owner=None, frozen_cohort=None, cohort_source_owner=None,
                 batch_local_dependencies=False, compact_model_input=False, core_recovery_enabled=False,
                 economic_method_scenarios=False, personal_holder_context=None, model_plan=None):
        self._model_plan = model_plan
        if model_plan is not None:
            model_plan.validate()
            if model_plan.cohort != frozen_cohort or model_plan.batch_local_dependencies != batch_local_dependencies:
                raise ValueError('production_session_model_plan_scope')
        if type(economic_method_scenarios) is not bool:
            raise ValueError('explicit_economic_method_scenario_policy_required')
        self.economic_method_scenarios = economic_method_scenarios
        self.valuation_method_bundles = {}
        self.personal_holder_context = deepcopy(personal_holder_context)
        self._personal_holder_context_sha256 = (digest(self.personal_holder_context)
                                               if self.personal_holder_context is not None else None)
        if self.personal_holder_context is not None:
            from app.services.exact_research_holder_review import validate_context
            validate_context(self.personal_holder_context)
            if (frozen_cohort is None or len(frozen_cohort.subjects) != 1
                    or self.personal_holder_context['ticker'] != frozen_cohort.subjects[0].ticker):
                raise ValueError('personal_holder_requires_exact_frozen_subject')
        if batch_local_dependencies and frozen_cohort is None:
            raise ValueError('partial_batch_requires_frozen_cohort')
        self.batch_local_dependencies = batch_local_dependencies
        self.compact_model_input = compact_model_input
        if core_recovery_enabled and not batch_local_dependencies:
            raise ValueError('core_recovery_requires_batch_local_dependencies')
        self.core_recovery_enabled = core_recovery_enabled
        self._core_recovery_specs = {}
        self.unissued = {}
        self._failed_batches = set()
        if frozen_cohort is not None:
            from app.services.model_execution_plan import FrozenCohort
            if type(frozen_cohort) is not FrozenCohort:
                raise ValueError('frozen_canonical_cohort_required')
            frozen_cohort.verify_source_owner(cohort_source_owner)
            if (frozen_cohort.run_id, frozen_cohort.source_generation) != (generation_id, source_generation_id or generation_id):
                raise ValueError('model_cohort_session_generation_drift')
            if digest(cohort_source_owner.source(market)) != digest(source):
                raise ValueError('model_cohort_original_consumed_source_drift')
        elif cohort_source_owner is not None:
            raise ValueError('explicit_frozen_cohort_required')
        self._frozen_cohort, self._cohort_source_owner = frozen_cohort, cohort_source_owner
        if type(manual_native_v1) is not bool or bool(manual_source_owner is not None) != manual_native_v1:
            raise ValueError("EXPLICIT_MANUAL_SOURCE_GATE_REQUIRED")
        if manual_native_v1:
            from app.services.canonical_native_source_owner import CanonicalPreparedSourceOwner
            if type(manual_source_owner) is not CanonicalPreparedSourceOwner or authority_native_v2:
                raise ValueError("SEPARATE_MANUAL_SOURCE_CAPABILITY_REQUIRED")
            if digest(manual_source_owner.source(market)) != digest(source):
                raise ValueError("MANUAL_SOURCE_EXTRACTION_MISMATCH")
        self._manual_source_owner = manual_source_owner
        if type(authority_native_v2) is not bool:
            raise ValueError("EXPLICIT_NATIVE_SESSION_GATE_REQUIRED")
        if not authority_native_v2 and (native_owner_parent is not None or native_parent_scope is not None):
            raise ValueError("NATIVE_PARENT_REQUIRES_EXPLICIT_GATE")
        self._native_owner_parent = None
        self._native_parent_scope = None
        if authority_native_v2:
            from app.services.native_owner_session import BackendOwnerParent
            if not isinstance(native_owner_parent, BackendOwnerParent) or not isinstance(native_parent_scope, dict):
                raise ValueError("BACKEND_PARENT_CAPABILITY_REQUIRED")
            if (native_parent_scope.get("market"), native_parent_scope.get("generation_id"),
                    native_parent_scope.get("source_generation_id")) != (market, generation_id, source_generation_id or generation_id):
                raise ValueError("NATIVE_SESSION_GENERATION_MISMATCH")
            native_owner_parent.verify_scope(**native_parent_scope)
            self._native_owner_parent = native_owner_parent
            self._native_parent_scope = dict(native_parent_scope)
        self.root = Path(root)
        self.report, self.sealed = self.root / "report", self.root / "sealed"
        self.requests = self.sealed / "requests"
        self.market = market
        self.gen, self.source_gen = generation_id, source_generation_id or generation_id
        self.source = deepcopy(source)
        self.prepared, self.fresh_stocks, self.projected = (deepcopy(source[k]) for k in ("prepared", "stocks", "markets"))
        if source["source_generation_id"] != self.source_gen or set(self.projected) != {market}:
            raise ValueError("production_monitoring_generation_or_market_drift")
        if set(self.prepared) != set(self.cohort_subjects()) or set(self.fresh_stocks) != set(self.prepared):
            raise ValueError("production_monitoring_current_cohort_gap")
        self.limitation_subjects = frozenset(frozen_cohort.limitation_subjects if frozen_cohort is not None else ())
        for ticker, row in self.prepared.items():
            expected_mode = "UNKNOWN_LIMIT" if ticker in self.limitation_subjects else "EVIDENCE_BASED"
            if (row["mode"] != expected_mode
                    or expected_mode == "UNKNOWN_LIMIT" and not row["recovery"]
                    or row["initial_chain"]["source_generation_id"] != self.source_gen
                    or row["initial_chain"]["execution_generation_id"] != generation_id
                    or self.fresh_stocks[ticker]["fresh_run_id"] != self.source_gen
                    or row["view_receipt"]["raw_source_sha256"] != digest(self.fresh_stocks[ticker])):
                raise ValueError("production_monitoring_subject_authority_gap")
        # The parent's snapshot may bind an outer collection envelope. This
        # separate local pin guards the source actually consumed by this session.
        self._native_source_content_sha256 = digest(self.source) if self._native_owner_parent is not None else None
        self._verify_native_source()
        for name in ("cores", "arows", "brows", "markets", "chains", "catalogs", "subjects", "caps", "ranges", "entries", "actx", "bctx"):
            setattr(self, name, {})
        self.limits = {stage: {} for stage in STAGE_NAMES.values()}
        self.stage_manifests, self.captured, self._accepted_batches = {}, {}, set()
        self._pending_output = None

    def _finalization_source(self):
        self._verify_native_source()
        for view, key in ((self.prepared, 'prepared'), (self.fresh_stocks, 'stocks'), (self.projected, 'markets')):
            if digest(view) != digest(self.source[key]):
                raise ValueError('finalization_private_view_drift')
        return (self.market, self.gen, self.source_gen, self._frozen_cohort.sha256, digest(self.source))

    def _validated_local_result(self, request, operation):
        """Run synchronous restoration and rendering under this VALIDATE request only."""
        if (request['stage'] != 'VALIDATE' or request['run_id'] != self.gen
                or self._frozen_cohort is None or self._active_local_read() is not None):
            raise ValueError('invalid_local_finalization_scope')
        entry = self._finalization_source()
        binding = request['snapshot']['child_binding']
        if (binding['consumed_source_sha256'] != entry[-1] or binding['cohort_sha256'] != self._frozen_cohort.sha256
                or binding['source_generation'] != self.source_gen or binding['market'] != self.market):
            raise ValueError('finalization_source_binding_drift')
        owner = self._cohort_source_owner
        seeds = (self._cohort_source_owner.finalization_limitation_seeds(self.limitation_subjects)
                 if self.limitation_subjects else {})
        read = SimpleNamespace(session=self, thread=get_ident(), task=asyncio.current_task(), active=True, seeds=seeds)
        token = _finalization_read.set(read)
        try:
            result = operation()
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise ValueError('async_finalization_forbidden')
        finally:
            read.active = False
            _finalization_read.reset(token)
        if (self._cohort_source_owner is not owner or self._finalization_source() != entry or self.limitation_subjects
                and self._cohort_source_owner.finalization_limitation_seeds(self.limitation_subjects) != seeds):
            raise ValueError('finalization_source_drift')
        return result

    def _active_local_read(self):
        read = _finalization_read.get()
        return read if (read and read.active and read.session is self and read.thread == get_ident()
                        and read.task is asyncio.current_task()) else None

    def _verify_native_source(self):
        private = getattr(self, 'personal_holder_context', None)
        if ((digest(private) if private is not None else None)
                != getattr(self, '_personal_holder_context_sha256', None)):
            raise ValueError('personal_holder_session_context_drift')
        if self._active_local_read() is not None:
            return
        if self._frozen_cohort is not None:
            self._frozen_cohort.verify_source_owner(self._cohort_source_owner)
            if digest(self._cohort_source_owner.source(self.market)) != digest(self.source):
                raise ValueError('model_cohort_original_consumed_source_drift')
        if self._manual_source_owner is not None:
            relationship = self._manual_source_owner.relationship(self.market)
            if (self.gen, self.source_gen) != (
                    relationship["generation_id"], relationship["source_generation_id"]):
                raise ValueError("MANUAL_SOURCE_GENERATION_MISMATCH")
            if digest(self._manual_source_owner.source(self.market)) != digest(self.source):
                raise ValueError("MANUAL_SOURCE_EXTRACTION_MISMATCH")
            if (digest(self.prepared) != digest(self.source["prepared"])
                    or digest(self.fresh_stocks) != digest(self.source["stocks"])
                    or digest(self.projected) != digest(self.source["markets"])):
                raise ValueError("NATIVE_SESSION_SOURCE_CONTENT_DRIFT")
        if self._native_owner_parent is None:
            return
        scope = self._native_parent_scope
        self._native_owner_parent.verify_scope(**scope)
        if self._manual_source_owner is not None:
            self._native_owner_parent.verify_consumed_source(self.source)
        if (self.market, self.gen, self.source_gen) != (
                scope["market"], scope["generation_id"], scope["source_generation_id"]):
            raise ValueError("NATIVE_SESSION_GENERATION_MISMATCH")
        if (digest(self.source) != self._native_source_content_sha256
                or digest(self.prepared) != digest(self.source["prepared"])
                or digest(self.fresh_stocks) != digest(self.source["stocks"])
                or digest(self.projected) != digest(self.source["markets"])):
            raise ValueError("NATIVE_SESSION_SOURCE_CONTENT_DRIFT")

    def attach_manual_native_parent(self, parent):
        from app.services.manual_native_owner import BackendManualNativeParent
        self._verify_native_source()
        if (self._manual_source_owner is None or self._native_owner_parent is not None
                or type(parent) is not BackendManualNativeParent
                or "CORE" in self.captured):
            raise ValueError("MANUAL_NATIVE_PARENT_ATTACHMENT_DENIED")
        scope = parent.scope
        if (scope["market"], scope["generation_id"], scope["source_generation_id"]) != (
                self.market, self.gen, self.source_gen):
            raise ValueError("NATIVE_SESSION_GENERATION_MISMATCH")
        parent.verify_consumed_source(self.source)
        self._native_owner_parent, self._native_parent_scope = parent, scope
        self._native_source_content_sha256 = digest(self.source)
        self._verify_native_source()

    def native_manual_request(self, ticker):
        from app.services.manual_native_owner import BackendManualNativeParent
        owner = self.native_owner()
        if type(owner) is not BackendManualNativeParent:
            raise ValueError("MANUAL_NATIVE_INPUT_PARENT_REQUIRED")
        return owner.request(ticker)

    def native_owner(self):
        if self._native_owner_parent is None:
            raise ValueError("NATIVE_SESSION_FEATURE_DISABLED")
        self._verify_native_source()
        return self._native_owner_parent

    def native_context_prompt(self, invocation_id, receipt):
        if self._manual_source_owner is not None:
            raise ValueError("MANUAL_INPUT_RECEIPT_IS_NOT_ACCEPTED_ECONOMIC_OWNERSHIP")
        return self.native_owner().context_prompt(invocation_id, receipt)

    def native_reported_economic_claim(self, invocation_id, receipt, packet):
        """Opt-in role evidence, never promoted to a complete accepted Core."""
        if self._manual_source_owner is not None:
            raise ValueError("MANUAL_INPUT_RECEIPT_IS_NOT_ACCEPTED_ECONOMIC_OWNERSHIP")
        return self.native_owner().reported_economic_claim(invocation_id, receipt, packet)

    def native_economic_candidate(self, invocation_id, receipt, candidate, *, packet=None):
        if self._manual_source_owner is not None:
            raise ValueError("MANUAL_INPUT_RECEIPT_IS_NOT_ACCEPTED_ECONOMIC_OWNERSHIP")
        owner = self.native_owner()
        result = owner.economic_candidate(invocation_id, receipt, candidate)
        if packet is not None:
            owner.verify_packet(invocation_id, receipt, candidate, packet)
        return result

    def batch_topology(self):
        size = self._model_plan.business_batch_size if self._model_plan is not None else 3
        rows = [row for row in domain.owner._batch_topology(cohort=self._frozen_cohort, batch_size=size)
                if row["market"] == self.market]
        if sorted(t for row in rows for t in row["subjects"]) != sorted(self.cohort_subjects()):
            raise ValueError("production_canonical_batch_topology_drift")
        if self.core_recovery_enabled:
            for row in rows:
                row['subjects'] = [t for t in row['subjects'] if t not in self.unissued]
            rows = [row for row in rows if row['subjects']]
        elif self.batch_local_dependencies:
            rows = [r for r in rows if not set(r['subjects'])&set(self.unissued)]
        return deepcopy(rows)

    def mark_batch_timeout(self, stage, request, omissions, *, maximum_attempts=2):
        def valid_omission(row):
            count = row.get('attempts')
            if maximum_attempts == 2:
                return row.get('status') == stage+'_UNISSUED_TIMEOUT' and count == 2
            if maximum_attempts != 3 or type(count) is not int:
                return False
            if row.get('status') in (stage+'_NOT_ATTEMPTED_DEADLINE', stage+'_NOT_ATTEMPTED_BUDGET'):
                return count == 0
            return (row.get('status') == stage+'_UNISSUED_TIMEOUT' and (count == 3 or
                count in (1, 2) and row.get('retry_not_attempted') in (
                    'NOT_ATTEMPTED_DEADLINE', 'NOT_ATTEMPTED_BUDGET')))

        key = (stage,request['batch'])
        if (not self.batch_local_dependencies or stage not in ('CORE','A','B','BUSINESS_CORE')
                or request not in self.captured.get(stage,()) or key in self._accepted_batches
                or key in self._failed_batches or set(omissions)!=set(request['subjects'])
                or set(omissions)&set(self.unissued)
                or any(not valid_omission(row)
                       or row['request_sha256']!=request['payload_sha256'] for row in omissions.values())):
            raise ValueError('production_partial_batch_scope')
        self._failed_batches.add(key)
        self.unissued.update(deepcopy(omissions))

    def build_core_recovery(self, parent, *, child_batch_id, ticker):
        """Rebuild one planned subject through the same Core capture as its parent."""
        key = (self.CORE_STAGE, parent['batch'])
        if (not self.core_recovery_enabled or parent not in self.captured.get(self.CORE_STAGE, ())
                or key in self._accepted_batches | self._failed_batches
                or parent['batch'] in self._core_recovery_specs or ticker not in parent['subjects']
                or type(child_batch_id) is not int
                or child_batch_id <= max(row['batch'] for row in self.batch_topology())
                or child_batch_id in self._core_recovery_specs
                or any(related == (parent['batch'], ticker) for related in self._core_recovery_specs.values())):
            raise ValueError('production_core_recovery_capture_scope')
        self._core_recovery_specs[child_batch_id] = (parent['batch'], ticker)
        request = self._capture_core(dict(market=self.market, batch=child_batch_id, subjects=[ticker]))
        self.captured[self.CORE_STAGE].append(deepcopy(request))
        return request

    def mark_core_recovery(self, parent, rows):
        from app.services.model_timeout_retry import CORE_RECOVERY_NOT_ATTEMPTED
        from app.services.model_subject_partition import OMISSION_STATUSES

        parent_key = (self.CORE_STAGE, parent['batch'])
        if (not self.core_recovery_enabled or parent not in self.captured.get(self.CORE_STAGE, ())
                or parent_key in self._accepted_batches | self._failed_batches
                or set(rows) != set(parent['subjects'])
                or any(rows[t] != self.unissued[t] or rows[t]['status'] not in OMISSION_STATUSES
                       for t in set(rows) & set(self.unissued))):
            raise ValueError('production_core_recovery_parent_scope')
        children = {ticker: batch for batch, (original, ticker) in self._core_recovery_specs.items()
                    if original == parent['batch']}
        settled = set()
        for ticker, row in rows.items():
            child_key = (self.CORE_STAGE, children.get(ticker))
            status = row['status']
            if status == 'ACCEPTED' and child_key in self._accepted_batches:
                continue
            if status in OMISSION_STATUSES and child_key in self._accepted_batches and rows[ticker] == self.unissued.get(ticker):
                continue
            if status in CORE_RECOVERY_NOT_ATTEMPTED and child_key not in self._accepted_batches:
                if child_key[-1] is not None:
                    settled.add(child_key)
                continue
            if status == self.CORE_STAGE+'_UNISSUED_TIMEOUT' and child_key[-1] is not None and child_key not in self._accepted_batches:
                settled.add(child_key)
                continue
            raise ValueError('production_core_recovery_child_scope')
        self._failed_batches.update({parent_key, *settled})
        self.unissued.update(deepcopy({ticker: row for ticker, row in rows.items() if row['status'] != 'ACCEPTED'}))

    def cohort_subjects(self):
        return UNIVERSE[self.market] if self._frozen_cohort is None else self._frozen_cohort.market_subjects.get(self.market, ())

    def ordinary_subjects(self):
        return tuple(t for t in self.cohort_subjects()
                     if t not in self.limitation_subjects and t not in self.unissued)

    def decision_batch_topology(self):
        rows = self.batch_topology()
        for row in rows:
            row["subjects"] = [t for t in row["subjects"] if t not in self.limitation_subjects]
        return [row for row in rows if row["subjects"]]

    def limitation_decision(self, ticker):
        self._verify_native_source()
        limited = self.limitation_subjects
        active = limited-set(self.unissued)
        if (ticker not in active or set(self.limits["core"])-set(self.unissued) != active
                or set(self.limits["pass-a"])-set(self.unissued) != active
                or self.limits["pass-b"] or any(limited & set(x) for x in (self.cores, self.arows, self.brows))):
            raise ValueError("production_limitation_stage_coverage")
        return deepcopy(self.limits["pass-a"][ticker])

    def limitation_seed(self, ticker):
        self._verify_native_source()
        if ticker not in self.limitation_subjects:
            raise ValueError("production_limitation_seed_outside_scope")
        read = self._active_local_read()
        if read is not None:
            return deepcopy(read.seeds[ticker])
        return self._cohort_source_owner.limitation_seed(ticker)

    def verify_model_build(self, stage, request):
        if self._active_local_read() is not None:
            raise ValueError('model_dispatch_during_local_finalization')
        self._verify_native_source()
        if request not in self.captured.get(stage, ()):
            raise ValueError('production_model_build_not_captured')
        path = Path(request['directory'])
        schema = json.loads((path/'internal-semantic-schema.json').read_bytes())
        if (json.loads((path/'request-receipt.json').read_bytes()) != request
                or digest(request['payload']) != request['payload_sha256']
                or json.loads((path/'provider-wire-schema.json').read_bytes()) != request['payload']['response_schema']
                or digest(schema) != request['internal_schema_sha256']
                or (path/'prompt.txt').read_text() != request['payload']['prompt']):
            raise ValueError('production_model_build_receipt_or_source_drift')
        verify_model_input_files(path, request, schema)
        core_wire.verify_request(stage, request, schema)

    def valuation_context(self, ticker):
        return deepcopy(self.source["valuation_contexts"][ticker])

    def receipt(self, path, value):
        durable_json(path, value, exclusive=True)
        if value.get("status") != "PASS":
            from app.services.model_subject_partition import (
                ResponseValidationError, response_errors, response_receipt_is_subject_error,
            )
            pending = getattr(self, '_pending_output', None)
            stage = pending[0] if pending is not None else None
            errors = response_errors(value)
            if response_receipt_is_subject_error(value, stage=stage):
                raise ResponseValidationError(errors)
            raise ValueError('; '.join(errors))

    def freeze_stage(self, stage, requests):
        self._verify_native_source()
        if self._manual_source_owner is not None and stage != "market":
            raise ValueError("MANUAL_NATIVE_ECONOMIC_CONSUMER_CONTRACT_PENDING")
        value = {"generation_id": self.gen, "requests": requests}
        durable_json(self.sealed / (stage + "-request-freeze.json"), value, exclusive=True)
        self.stage_manifests[stage] = digest(value)

    def capture(self, stage_name, spec, context, schema, prompt):
        self._verify_native_source()
        if stage_name in {'core', 'pass-b'}:
            from app.services.decision_comparison_guidance import (
                MARKER, VERSION, financial_guidance_for, b_guidance_for,
            )
            # A new prompt view only. Original source contexts and preserved
            # request files are not rewritten or given new evidence authority.
            context = deepcopy(context)
            for row in context.values():
                if isinstance(row, dict) and row.get('economic_context'):
                    row[MARKER] = VERSION
            if guidance := financial_guidance_for(context):
                prompt += '\n' + guidance
            if stage_name == 'pass-b' and (guidance := b_guidance_for(context)):
                prompt += '\n' + guidance
        if stage_name in {'core', 'pass-a', 'pass-b'}:
            from app.services.business_quality_guidance import filing_coverage_guidance
            if guidance := filing_coverage_guidance(context):
                prompt += '\n' + guidance
        if self._manual_source_owner is not None and stage_name != "market":
            # Input visibility is not a complete economic output contract. Until
            # that adapter is qualified, do not fall back to legacy Core batches.
            raise ValueError("MANUAL_NATIVE_ECONOMIC_CONSUMER_CONTRACT_PENDING")
        batches = self.decision_batch_topology if stage_name == "pass-b" else self.batch_topology
        expected = [] if stage_name == "market" else next(
            (s["subjects"] for s in batches() if s["batch"] == spec["batch"]), None)
        if stage_name == 'core' and spec['batch'] in self._core_recovery_specs:
            _, ticker = self._core_recovery_specs[spec['batch']]
            expected = [ticker]
        if spec["market"] != self.market or spec["subjects"] != expected:
            raise ValueError("production_request_subject_scope")
        if stage_name in {"core", "pass-a"}:
            require_direction_isolation(context)
            require_direction_isolation(schema)
        if stage_name == "pass-b" and set(context) != set(expected):
            raise ValueError("production_pass_b_context_scope")
        if stage_name == "pass-b" and any(context[t].get("valuation_context") != self.valuation_context(t) for t in expected):
            raise ValueError("production_pass_b_valuation_visibility_drift")
        wire, projection = (core_wire.project_schema(schema) if stage_name == 'core'
                            else domain.owner.project_provider_wire_schema(schema))
        output_projection = projection.get('output_projection')
        if output_projection is not None:
            prompt += '\n' + core_wire.PROMPT_RULE
        scan = domain.owner.scan_provider_structured_output_schema(wire)
        if scan["status"] != "PASS":
            raise ValueError("production_provider_wire_schema_gap")
        destination = self.requests / stage_name / self.market / f"batch-{spec['batch']:02d}"
        compact = getattr(self, 'compact_model_input', False)
        if compact:
            projected, _ = project_context(stage_name, context)
            if stage_name in {'core', 'pass-a'}:
                require_direction_isolation(projected)
            prompt = projection_prompt(stage_name, prompt)
        else:
            context = projected = model_wire_context(stage_name, context)
        payload = dict(prompt=frozen_context_prompt(stage_name, prompt, projected),
                       input=deepcopy(projected), response_schema=wire)
        for name, value in (("subject-context", context), ("internal-semantic-schema", schema),
                            ("provider-wire-schema", wire), ("provider-wire-projection", projection), ("provider-dialect-scan", scan)):
            durable_json(destination / (name + ".json"), value, exclusive=True)
        durable_bytes(destination / "prompt.txt", payload["prompt"].encode(), exclusive=True)
        request = {"directory": str(destination), **spec, "stage": stage_name,
            "execution_generation_id": self.gen, "source_generation_id": self.source_gen,
            "payload": payload, "payload_sha256": digest(payload), "internal_schema_sha256": digest(schema)}
        if output_projection is not None:
            request['output_projection'] = deepcopy(output_projection)
        if compact:
            receipt = projection_receipt(stage_name, spec['subjects'], context, payload, validation_schema=schema)
            durable_json(destination / 'wire-context.json', projected, exclusive=True)
            durable_json(destination / 'wire-projection.json', receipt, exclusive=True)
            request['wire_projection_sha256'] = digest(receipt)
        durable_json(destination / "request-receipt.json", request, exclusive=True)
        return request

    def build(self, stage):
        self._verify_native_source()
        if self._manual_source_owner is not None and stage != "MARKET" and self._native_owner_parent is None:
            raise ValueError("MANUAL_NATIVE_ADMISSION_REQUIRED_BEFORE_CORE")
        if self._manual_source_owner is not None and stage != "MARKET":
            raise ValueError("MANUAL_NATIVE_ECONOMIC_CONSUMER_CONTRACT_PENDING")
        if stage not in STAGE_NAMES or stage in self.captured:
            raise ValueError("production_request_rebuild_or_unknown_stage")
        previous = list(STAGE_NAMES)[:list(STAGE_NAMES).index(stage)]
        settled = self._accepted_batches | self._failed_batches
        if any(name not in self.captured or any((name, r["batch"]) not in settled for r in self.captured[name]) for name in previous):
            raise ValueError("production_upstream_stage_incomplete")
        if stage == "MARKET":
            ctx = self.projected[self.market]["context"]
            rows = [self.capture("market", dict(market=self.market, batch=1, subjects=[]), ctx,
                domain.market_owner.market_schema(ctx), domain.market_owner.prompt_for(ctx))]
        elif stage == "CORE":
            rows = [self._capture_core(spec) for spec in self.batch_topology()]
        else:
            rows = self.before_a() if stage == "A" else self.before_b()
        self.captured[stage] = deepcopy(rows)
        return rows

    def _capture_core(self, spec):
        contexts, regular = {}, {}
        for ticker in spec['subjects']:
            if ticker in self.limitation_subjects:
                contexts[ticker] = self.limit_context(ticker)
                continue
            self.chain(ticker)
            contexts[ticker] = regular[ticker] = {
                **self.prepared[ticker]['core_input'], 'authority': self.chains[ticker]['authority']}
        schema = domain.add_limits(domain.c.schemas.core_schema(regular), self.prepared, spec['subjects'])
        return self.capture('core', spec, contexts, schema, domain.c.schemas.CORE_PROMPT + '\n' + domain.c.LIMIT_PROMPT)

    def invoke(self, stage, spec, request):
        expected_stage, expected_spec, expected_request, output, destination = self._pending_output
        if (stage, spec, request) != (expected_stage, expected_spec, expected_request):
            raise ValueError("production_canonical_accept_scope")
        return deepcopy(output), destination

    def accept(self, stage, request, output, *, isolate_output=False, response_form_failure=False):
        self._verify_native_source()
        if self._manual_source_owner is not None and stage != "MARKET":
            raise ValueError("MANUAL_NATIVE_ECONOMIC_CONSUMER_CONTRACT_PENDING")
        if (request not in self.captured.get(stage, ())
                or (stage,request["batch"]) in self._accepted_batches|self._failed_batches):
            raise ValueError("production_response_scope_or_duplicate")
        destination = Path(request["directory"])
        schema = json.loads((destination / "internal-semantic-schema.json").read_bytes())
        if (digest(schema) != request["internal_schema_sha256"]
                or digest(request["payload"]) != request["payload_sha256"]):
            raise ValueError("production_internal_schema_or_request_drift")
        verify_model_input_files(destination, request, schema)
        output_wire_schema = core_wire.verify_request(stage, request, schema)
        spec = {k: request[k] for k in ("market", "batch", "subjects")}
        validated = self.sealed / "validated" / stage / str(request["batch"])
        if isolate_output:
            if not self.batch_local_dependencies or stage not in ('CORE', 'A', 'B'):
                raise ValueError('subject_partition_not_authorized_for_stage')
            return self._accept_subjects(stage, request, output, schema, spec, validated,
                                         response_form_failure=response_form_failure,
                                         output_wire_schema=output_wire_schema)
        if output_wire_schema is not None:
            if domain.owner.validate_json_schema(output, output_wire_schema):
                raise ValueError('core_facet_provider_output_schema')
            output, proof = core_wire.expand_output(output, projection=request['output_projection'])
            durable_json(validated/'core-output-expansion.json', proof, exclusive=True)
        if domain.owner.validate_json_schema(output, schema):
            raise ValueError("production_internal_schema_or_request_drift")
        self._pending_output = (STAGE_NAMES[stage], spec, request, output, validated)
        try:
            getattr(domain.CanonicalMonitoringDomain, STAGE_NAMES[stage].replace("-", "_"))(self, spec, request)
        finally:
            self._pending_output = None
        self._accepted_batches.add((stage, request["batch"]))
        if stage == "MARKET" and self._manual_source_owner is not None:
            from app.services.manual_native_owner import record_original_market_acceptance
            record_original_market_acceptance(self, request, output)

    def _accept_subjects(self, stage, request, output, schema, spec, destination, *, response_form_failure=False,
                         output_wire_schema=None):
        from app.services.model_subject_partition import ResponseValidationError, split_subject_output
        shape_schema = output_wire_schema if output_wire_schema is not None else schema
        ready, rejected = split_subject_output(stage, output, shape_schema, request['subjects'],
            lambda row, node: domain.owner.validate_json_schema(row, node, root=shape_schema))
        if response_form_failure:
            if output is not None or ready:
                raise ValueError('subject_partition_invalid_form_failure')
            rejected = {t: dict(classification='RESPONSE_FORM_FAILURE', errors=['response_json_invalid'])
                        for t in request['subjects']}
        accepted = []
        for ticker in request['subjects']:
            if ticker not in ready:
                continue
            if output_wire_schema is not None:
                expanded, proof = core_wire.expand_output(ready[ticker], projection=request['output_projection'])
                root = next(key for key, rows in expanded.items() if ticker in rows)
                if domain.owner.validate_json_schema(expanded[root][ticker],
                        schema['properties'][root]['properties'][ticker], root=schema):
                    raise ValueError('core_facet_canonical_expansion_drift')
                durable_json(destination/'subjects'/ticker/'core-output-expansion.json', proof, exclusive=True)
                ready[ticker] = expanded
            singleton = dict(spec, subjects=[ticker])
            self._pending_output = (STAGE_NAMES[stage], singleton, request,
                                    ready[ticker], destination/'subjects'/ticker)
            try:
                getattr(domain.CanonicalMonitoringDomain, STAGE_NAMES[stage].replace('-', '_'))(
                    self, singleton, request)
            except ResponseValidationError as exc:
                rejected[ticker] = dict(classification='SEMANTIC_REJECT', errors=exc.errors)
                # No failed row can survive in downstream domain stores.
                for field in ('cores', 'arows', 'brows', 'valuation_method_bundles'):
                    getattr(self, field, {}).pop(ticker, None)
                for rows in self.limits.values():
                    rows.pop(ticker, None)
            else:
                accepted.append(ticker)
            finally:
                self._pending_output = None
        report = dict(contract='subject-output-validation-v1', stage=stage, batch=request['batch'],
            request_sha256=request['payload_sha256'], requested_subjects=list(request['subjects']),
            accepted_subjects=accepted, rejected=rejected)
        durable_json(destination/'subject-validation.json', report, exclusive=True)
        self._accepted_batches.add((stage, request['batch']))
        return report

    def apply_subject_partition(self, stage, request, proof, omissions):
        from app.services.model_subject_partition import CONTRACT
        key = (stage, request['batch'])
        if (not self.batch_local_dependencies or key not in self._accepted_batches
                or request not in self.captured.get(stage, ()) or proof.get('contract') != CONTRACT
                or proof['stage'] != stage or proof['request_sha256'] != request['payload_sha256']
                or proof['requested_subjects'] != list(request['subjects'])
                or set(omissions) != set(proof['rejected']) or set(omissions) & set(self.unissued)):
            raise ValueError('production_subject_partition_scope_drift')
        self.unissued.update(deepcopy(omissions))

    def b2_request(self, ticker):
        self._verify_native_source()
        if self._manual_source_owner is not None:
            raise ValueError("MANUAL_NATIVE_B2_COVERAGE_CENSUS_NOT_AUTHORIZED")
        ordinary = set(self.ordinary_subjects())
        if ticker not in ordinary or set(self.brows) != ordinary:
            raise ValueError("production_b2_requires_complete_b")
        from app.services.detailed_stock_message_service import kr_flow_model_context
        first = b1.build_request(settings=SimpleNamespace(newbuyer_qualified_valuation_shadow=True),
            context=shadow_request_context(self.bctx[ticker], self.fresh_stocks[ticker]),
            accepted=self.brows[ticker], core=self.cores[ticker], pass_a=self.arows[ticker],
            source_generation_id=self.source_gen, valuation_view=self.fresh_stocks[ticker]['valuation_view'],
            forward_view=self.source.get('forward_views', {}).get(ticker) if self.market=='kr' else None,
            valuation_method_bundle=self.valuation_method_bundles.get(ticker),
            technical_flow_context=kr_flow_model_context(self.fresh_stocks[ticker],
                ticker=ticker, market=self.market, security_id=self.bctx[ticker]['valuation_context']['security_id'],
                source_context=self.bctx[ticker]))
        subject = first["subject"]
        legacy = []
        for ref in subject["capability"]["confidence"] + subject["capability"]["quality"]:
            claim = next(r for r in subject["frozen_business_claims"] if r["claim_ref"] == ref)
            effect = self.cores[ticker]["effects"][ref]
            legacy.append(dict(ticker=ticker, claim_ref=ref, effect=effect["effect"],
                existing_materiality=effect["materiality"], legacy_claim_sha256=digest(claim)))
        coverage, census = self.source["coverage"], self.source["census"]
        return b2.build_request(enabled=True, v1_request=first, coverage=coverage, census=census,
            coverage_sha=coverage["receipt_sha256"], census_sha=census["receipt_sha256"], legacy_records=legacy,
            step2_quality=True, compact_wire=getattr(self, 'compact_model_input', False),
            personal_holder_context=self.personal_holder_context)
