"""Pure cohort/topology compilation. Hashes bind plans; they grant no source rights."""
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import json
import re
from zoneinfo import ZoneInfo

from app.services.unified_snapshot_contract import digest, encoded
from app.services.vnext_execution_profile import SOL_HIGH_V1, SOL_HIGH_V2, SOL_62_HIGH_V1, SOL_HIGH_PROFILES, profile_from_contract
from app.services.analysis_execution_policy import runtime_policy_for_profile, is_modern_sol_profile
from app.services.analysis_topology import LEGACY, INTEGRATED, TOPOLOGIES, BUSINESS, DECISION, is_business, is_decision

CONTRACT = 'dynamic-cohort-model-execution-plan-v1'
CORE_SINGLETON_RETRY = 'SPLIT_SINGLETON_V1'
CORE_SINGLETON_RETRY_V2 = 'SPLIT_SINGLETON_V2'


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{64}', value):
        raise ValueError('model_plan_sha_required')
    return value


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError('model_cohort_aware_time_required')
    return result.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class CohortSubject:
    market: str
    ticker: str
    security_id: str
    available_at: str
    owner_subject_sha256: str


@dataclass(frozen=True)
class FrozenCohort:
    run_id: str
    source_generation: str
    assessment_date: str
    effective_at: str
    cutoff: str
    subjects: tuple[CohortSubject, ...]
    source_owner_bindings: tuple[tuple[str, str], ...]
    feature_scope_sha256: str
    planning_only: bool = True
    limitation_subjects: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.run_id or not self.source_generation or type(self.planning_only) is not bool:
            raise ValueError('model_cohort_identity_required')
        assessment_date = date.fromisoformat(self.assessment_date)
        object.__setattr__(self, 'effective_at', _instant(self.effective_at))
        object.__setattr__(self, 'cutoff', _instant(self.cutoff))
        if self.effective_at > self.cutoff:
            raise ValueError('model_cohort_effective_after_cutoff')
        # The producer defines the assessment date in KST; UTC instants stay unchanged.
        cutoff_date = datetime.fromisoformat(self.cutoff).astimezone(ZoneInfo('Asia/Seoul')).date()
        if assessment_date > cutoff_date:
            raise ValueError('model_cohort_future_assessment')
        rows = []
        for row in self.subjects:
            if type(row) is not CohortSubject or row.market not in ('us', 'kr') or not row.ticker or not row.security_id:
                raise ValueError('model_cohort_subject_identity')
            available = _instant(row.available_at)
            if available > self.cutoff:
                raise ValueError('model_cohort_future_availability')
            _sha(row.owner_subject_sha256)
            rows.append(CohortSubject(row.market, row.ticker, row.security_id, available, row.owner_subject_sha256))
        if (len({(r.market, r.ticker) for r in rows}) != len(rows)
                or len({r.security_id for r in rows}) != len(rows)):
            raise ValueError('model_cohort_duplicate_security')
        object.__setattr__(self, 'subjects', tuple(sorted(rows, key=lambda r: (r.market, r.ticker, r.security_id))))
        limits = self.limitation_subjects
        if (type(limits) is not tuple or any(type(t) is not str for t in limits)
                or tuple(sorted(set(limits))) != limits
                or limits and (len({r.market for r in rows}) != 1
                    or not set(limits) <= {r.ticker for r in rows})):
            raise ValueError('model_cohort_limitation_scope')
        bindings = tuple(sorted(self.source_owner_bindings))
        if len(dict(bindings)) != len(bindings) or set(dict(bindings)) != {r.market for r in rows}:
            raise ValueError('model_cohort_owner_market_coverage')
        for _, pin in bindings:
            _sha(pin)
        object.__setattr__(self, 'source_owner_bindings', bindings)
        _sha(self.feature_scope_sha256)

    def to_dict(self):
        value = asdict(self)
        if not self.limitation_subjects:
            value.pop('limitation_subjects')
        return json.loads(encoded(value))

    @property
    def sha256(self):
        return digest(self.to_dict())

    @property
    def market_subjects(self):
        return {m: tuple(r.ticker for r in self.subjects if r.market == m)
                for m in ('us', 'kr') if any(r.market == m for r in self.subjects)}

    def verify_source_owner(self, owner):
        """Only the existing original live owner can admit a runtime cohort."""
        from app.services.canonical_native_source_owner import CanonicalPreparedSourceOwner
        from app.services.scoped_monitoring_research import ScopedPreparedResearchOwner
        if self.planning_only or type(owner) not in (CanonicalPreparedSourceOwner, ScopedPreparedResearchOwner):
            raise ValueError('TYPED_GAP_REGISTERED_COHORT_SOURCE_OWNER_REQUIRED')
        for market, subjects in self.market_subjects.items():
            if type(owner) is ScopedPreparedResearchOwner:
                relation, resolved = owner.resolve_cohort(market)
            else:
                relation, resolved = owner.relationship(market), None
            if (digest(relation) != dict(self.source_owner_bindings)[market]
                    or relation['generation_id'] != self.run_id
                    or relation['source_generation_id'] != self.source_generation
                    or set(relation['subjects']) != set(subjects)):
                raise ValueError('model_cohort_original_owner_scope_drift')
            for row in (r for r in self.subjects if r.market == market):
                original = resolved[row.ticker] if resolved is not None else owner.resolve_subject(row.ticker)
                expected_mode = 'UNKNOWN_LIMIT' if row.ticker in self.limitation_subjects else 'EVIDENCE_BASED'
                if self.limitation_subjects and (type(owner) is not ScopedPreparedResearchOwner
                        or original['prepared']['mode'] != expected_mode):
                    raise ValueError('model_cohort_original_owner_mode_drift')
                # Canonical identities must come from the verified source, not UI tickers.
                def identities(value):
                    if isinstance(value, dict):
                        for key, cell in value.items():
                            if key == 'canonical_security_id' and isinstance(cell, str):
                                yield cell
                            else:
                                yield from identities(cell)
                    elif isinstance(value, (tuple, list)):
                        for cell in value:
                            yield from identities(cell)
                if (set(identities(original)) != {row.security_id}
                        or relation['subject_sha256'][row.ticker] != row.owner_subject_sha256
                        or _instant(original['cutoff']) != self.cutoff
                        or row.available_at != _instant(original['cutoff'])):
                    raise ValueError('TYPED_GAP_REGISTERED_CANONICAL_ID_OR_SOURCE_TIME')


@dataclass(frozen=True)
class PlannedModelSlot:
    slot_id: str
    market: str
    stage: str
    batch_id: int | None
    subjects: tuple[str, ...]
    security_ids: tuple[str, ...]
    source_generation: str
    cohort_sha256: str
    execution_profile: str
    dependencies: tuple[str, ...]
    retry_of_slot: str | None = None

    def to_dict(self):
        row = asdict(self)
        if self.retry_of_slot is None:
            del row['retry_of_slot']
        return row


@dataclass(frozen=True)
class ModelExecutionPlan:
    cohort: FrozenCohort
    topology: str
    slots: tuple[PlannedModelSlot, ...]
    execution_profile: str = SOL_HIGH_V1.contract
    batch_local_dependencies: bool = False
    core_timeout_retry_mode: str | None = None
    core_recovery_slots: tuple[PlannedModelSlot, ...] = ()

    def to_dict(self):
        contract = ('dynamic-cohort-model-execution-plan-v3' if self.execution_profile == SOL_62_HIGH_V1.contract
                    else 'dynamic-cohort-model-execution-plan-v2' if self.execution_profile == SOL_HIGH_V2.contract else CONTRACT)
        result = dict(contract=contract, cohort=self.cohort.to_dict(), topology=self.topology,
                    execution_profile=self.execution_profile, slots=json.loads(encoded([s.to_dict() for s in self.slots])))
        if self.execution_profile == SOL_62_HIGH_V1.contract:
            result['runtime_policy'] = runtime_policy_for_profile(self.execution_profile).to_dict()
        if self.batch_local_dependencies:
            result['batch_local_dependencies'] = True
        if self.core_timeout_retry_mode is not None or self.core_recovery_slots:
            result.update(core_timeout_retry_mode=self.core_timeout_retry_mode,
                core_recovery_slots=json.loads(encoded([s.to_dict() for s in self.core_recovery_slots])))
        return result

    @property
    def sha256(self):
        return digest(self.to_dict())

    @property
    def business_batch_size(self):
        return runtime_policy_for_profile(self.execution_profile).business_batch_size

    def validate(self):
        expected = compile_model_plan(self.cohort, topology=self.topology,
            batch_local_dependencies=self.batch_local_dependencies, core_timeout_retry_mode=self.core_timeout_retry_mode,
            execution_profile=self.execution_profile)
        if expected.to_dict() != self.to_dict():
            raise ValueError('model_stage_plan_drift_or_missing_slot')

    def slot(self, slot_id):
        rows = [s for s in self.all_slots if s.slot_id == slot_id]
        if len(rows) != 1:
            raise ValueError('model_plan_slot_unknown_or_duplicate')
        return rows[0]

    @property
    def all_slots(self):
        return self.slots + self.core_recovery_slots

    @classmethod
    def from_dict(cls, value):
        raw = dict(value['cohort'])
        raw['subjects'] = tuple(CohortSubject(**s) for s in raw['subjects'])
        raw['source_owner_bindings'] = tuple(tuple(b) for b in raw['source_owner_bindings'])
        if 'limitation_subjects' in raw:
            raw['limitation_subjects'] = tuple(raw['limitation_subjects'])
        result = compile_model_plan(FrozenCohort(**raw), topology=value['topology'],
            batch_local_dependencies=value.get('batch_local_dependencies',False),
            core_timeout_retry_mode=value.get('core_timeout_retry_mode'),
            execution_profile=value.get('execution_profile', SOL_HIGH_V1.contract))
        if result.to_dict() != value:
            raise ValueError('model_stage_plan_drift_or_missing_slot')
        return result


def compile_model_plan(cohort, *, topology, batch_local_dependencies=False, core_timeout_retry_mode=None,
                       execution_profile=SOL_HIGH_V1.contract):
    profile = profile_from_contract(execution_profile)
    if profile not in SOL_HIGH_PROFILES:
        raise ValueError('model_plan_sol_high_profile_required')
    if type(batch_local_dependencies) is not bool or (batch_local_dependencies and topology not in TOPOLOGIES):
        raise ValueError('batch_local_dependency_scope')
    if type(cohort) is not FrozenCohort or topology not in (*TOPOLOGIES, 'SPLIT_RESEARCH'):
        raise ValueError('explicit_frozen_cohort_and_topology_required')
    if core_timeout_retry_mode is not None and (core_timeout_retry_mode != (
            CORE_SINGLETON_RETRY_V2 if is_modern_sol_profile(profile) else CORE_SINGLETON_RETRY)
            or not batch_local_dependencies or len(cohort.market_subjects) != 1):
        raise ValueError('core_singleton_retry_requires_single_market_batch_local_plan')
    from app.services.canonical_monitoring_helpers import _batch_topology
    if cohort.limitation_subjects and topology not in TOPOLOGIES:
        raise ValueError('mixed_limitation_canonical_topology_required')
    limits = set(cohort.limitation_subjects)
    slots = []
    def add(market, stage, batch, subjects, dependencies):
        securities = tuple(next(r.security_id for r in cohort.subjects if (r.market, r.ticker) == (market, t)) for t in subjects)
        row = dict(market=market, stage=stage, batch_id=batch, subjects=tuple(subjects), security_ids=securities,
                   source_generation=cohort.source_generation, cohort_sha256=cohort.sha256,
                   execution_profile=profile.contract, dependencies=tuple(dependencies))
        slot = PlannedModelSlot(slot_id=digest(row), **row)
        slots.append(slot)
        return slot.slot_id
    batches = _batch_topology(cohort=cohort, batch_size=runtime_policy_for_profile(profile).business_batch_size)
    for market, subjects in cohort.market_subjects.items():
        market_id = add(market, 'MARKET', None, (), ())
        if topology == 'SPLIT_RESEARCH':
            for ticker in subjects:
                blind = add(market, 'BLIND', None, (ticker,), (market_id,))
                add(market, 'ADJUDICATION', None, (ticker,), (blind,))
        elif topology == INTEGRATED:
            by_subject = {}
            for spec in (r for r in batches if r['market'] == market):
                slot = add(market, BUSINESS, spec['batch'], spec['subjects'], (market_id,))
                by_subject.update({ticker: slot for ticker in spec['subjects']})
            for ticker in (t for t in subjects if t not in limits):
                add(market, DECISION, None, (ticker,), (by_subject[ticker],))
        else:
            previous = (market_id,)
            by_batch = {}
            for stage in ('CORE', 'A', 'B'):
                rows = [(r['batch'], [t for t in r['subjects'] if stage != 'B' or t not in limits])
                    for r in batches if r['market'] == market]
                current = {}
                for batch,tickers in rows:
                    if not tickers:
                        continue
                    deps = ((market_id,) if stage=='CORE' else (by_batch[batch],)) if batch_local_dependencies else previous
                    current[batch] = add(market,stage,batch,tickers,deps)
                previous = tuple(current.values()) or previous
                by_batch = current
            for ticker in (t for t in subjects if t not in limits):
                deps = previous
                if batch_local_dependencies:
                    batch = next(r['batch'] for r in batches if r['market']==market and ticker in r['subjects'])
                    deps = (by_batch[batch],)
                add(market,'B2',None,(ticker,),deps)
    recovery = []
    if core_timeout_retry_mode is not None:
        parents = [s for s in slots if is_business(s.stage)]
        for parent in parents:
            for subject, security_id in zip(parent.subjects, parent.security_ids, strict=True):
                row = dict(market=parent.market, stage=parent.stage, batch_id=len(parents) + len(recovery) + 1, subjects=(subject,),
                    security_ids=(security_id,), source_generation=parent.source_generation,
                    cohort_sha256=parent.cohort_sha256, execution_profile=parent.execution_profile,
                    dependencies=parent.dependencies, retry_of_slot=parent.slot_id)
                recovery.append(PlannedModelSlot(slot_id=digest(row), **row))
    result = ModelExecutionPlan(cohort, topology, tuple(slots), execution_profile=profile.contract, batch_local_dependencies=batch_local_dependencies,
        core_timeout_retry_mode=core_timeout_retry_mode, core_recovery_slots=tuple(recovery))
    b_batches = sum(bool(set(b['subjects']) - limits) for b in batches)
    if (topology == 'CANONICAL_PRODUCTION'
            and len(slots) != len(cohort.market_subjects) + 2*len(batches) + b_batches + len(cohort.subjects) - len(limits)):
        raise ValueError('model_plan_formula_registry_mismatch')
    if topology == INTEGRATED and (not batch_local_dependencies or
            len(slots) != len(cohort.market_subjects) + len(batches) + len(cohort.subjects) - len(limits)):
        raise ValueError('integrated_plan_formula_or_dependency_mismatch')
    return result


def verify_mixed_render(plan, messages, limitation_receipts, *, omitted=(), include_summary=False):
    """Require exact per-ticker coverage; limitations consume no B or B2 slot."""
    limits = set(plan.cohort.limitation_subjects)
    if not limits:
        if limitation_receipts:
            raise ValueError('model_render_unplanned_limitations')
        return
    market, cohort_subjects = next(iter(plan.cohort.market_subjects.items()))
    subjects = set(cohort_subjects)
    omitted = set(omitted)
    ids = ['MARKET_' + market.upper(), *(['SUMMARY_' + market.upper()] if include_summary else []),
           *sorted(subjects-omitted)]
    by_id = {m['message_id']: m for m in messages}
    if (not omitted <= (subjects if plan.batch_local_dependencies else subjects-limits)
            or sorted(m['message_id'] for m in messages) != sorted(ids)
            or set(limitation_receipts) != limits-omitted
            or {s.subjects[0] for s in plan.slots if is_decision(s.stage)} != subjects-limits
            or {t for s in plan.slots if s.stage in ('B', DECISION) for t in s.subjects} != subjects-limits):
        raise ValueError('model_render_mixed_census')
    for ticker, message in by_id.items():
        if (message.get('NO_SEND') is not True or message.get('generation_id') != plan.cohort.run_id
                or not message.get('text')):
            raise ValueError('model_render_mixed_message_identity')
        if ticker in limits:
            if (message.get('decision_mode') != 'UNKNOWN_LIMIT'
                    or dict(plan_sha256=message['plan_sha256'], content_sha256=digest(message['text']),
                            decision_sha256=message['limitation_decision_sha256']) != limitation_receipts[ticker]):
                raise ValueError('model_render_limitation_receipt_mismatch')
        elif 'decision_mode' in message or 'limitation_decision_sha256' in message:
            raise ValueError('model_render_cross_subject_limitation')


def validate_slot_scope(plan, scope):
    plan.validate()
    slot = plan.slot(scope['slot_id'])
    subjects = list(slot.subjects)
    dependencies = set(slot.dependencies)
    if plan.core_timeout_retry_mode and slot.stage in ('A', 'B', DECISION):
        subjects = [t for t in slot.subjects if t in scope['subjects']]
        if not subjects:
            raise ValueError('model_worker_empty_recovered_subset')
    if plan.core_timeout_retry_mode and slot.stage in ('A', DECISION):
        children = {s.subjects[0]: s.slot_id for s in plan.core_recovery_slots
                    if s.retry_of_slot in slot.dependencies}
        if set(scope['dependency_outputs']) != dependencies:
            dependencies = {children[t] for t in subjects}
    expected = dict(plan_sha256=plan.sha256, cohort_sha256=plan.cohort.sha256,
        slot_id=slot.slot_id, market=slot.market, stage=slot.stage, batch_id=slot.batch_id,
        subjects=subjects, security_ids=[security for t, security in zip(slot.subjects, slot.security_ids, strict=True)
                                       if t in subjects],
        source_generation=slot.source_generation, execution_profile=slot.execution_profile,
        payload_sha256=_sha(scope['payload_sha256']), build_receipt_sha256=_sha(scope['build_receipt_sha256']),
        dependency_outputs=scope['dependency_outputs'])
    if slot.stage == 'B2' and plan.batch_local_dependencies and 'original_authorization_sha256' in scope:
        expected['original_authorization_sha256'] = _sha(scope['original_authorization_sha256'])
    if slot.retry_of_slot is not None:
        from app.services.model_timeout_retry import validate_core_recovery_lineage
        expected['core_recovery'] = validate_core_recovery_lineage(scope['core_recovery'],
            parent=slot.retry_of_slot, subject=slot.subjects[0])
    if (scope != expected or not isinstance(scope['dependency_outputs'], dict)
            or set(scope['dependency_outputs']) != dependencies):
        raise ValueError('model_worker_slot_scope_drift')
    for value in scope['dependency_outputs'].values():
        _sha(value)
