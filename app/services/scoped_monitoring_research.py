"""Explicit per-market research composition through original subject/market owners.

This is not a Source-only promotion or an alternate Full22 acquisition policy.
Existing registration capabilities and original preflights remain mandatory.
"""
from copy import deepcopy
import os
from datetime import datetime, timezone

from app.services import canonical_native_source_owner as original
from app.services import exact_research_admission as exact
from app.services import prospective_class_c_owner as registration
from app.services.canonical_market_projection import project_production_market_context
from app.services.canonical_monitoring_source import prepare_monitoring_source
from app.services.direction_timing_ownership_service import verified_owned_packet_view
from app.services.model_execution_plan import CohortSubject, FrozenCohort, _instant
from app.services.unified_snapshot_contract import digest

CONTRACT = 'scoped-original-monitoring-research-v1'
ACCEPTANCE = 'same-run-admitted-research-source-v1'


def _acceptance(row):
    result = dict(contract=ACCEPTANCE, generation_id=row['generation_id'],
        source_generation_id=row['source']['source_generation_id'], market=row['market'],
        subjects=list(row['subjects']), registration_sha256=row['registration_sha256'],
        registration_capture_receipt_sha256=row['registration_capture_receipt_sha256'],
        request_plan_sha256=row['request_plan_sha256'],
        source_sha256=row['source_sha256'], outer_sha256=row['outer_sha256'],
        accepted_at=row['accepted_at'], registration_cutoff=row['registration_cutoff'],
        model_input_cutoffs={t:row['source']['stocks'][t]['packet']['generated_at'] for t in row['subjects']},
        purpose='OFFLINE_READ_SAME_RUN_NOT_EXTERNAL_CALL_AUTHORITY')
    if row.get('exact_research_scope_sha256'):
        result['source_admission_purpose'] = exact.PURPOSE
        result['exact_research_scope_sha256'] = row['exact_research_scope_sha256']
    if row.get('retained_origin_sha256'):
        result['retained_origin_sha256'] = row['retained_origin_sha256']
        result['purpose'] = 'RETAINED_SOURCE_NEW_MODEL_ONLY_NO_SEND'
    return result


class ScopedPreparedResearchOwner(original.CanonicalPreparedSourceOwner):
    def _record(self):
        row = super()._record()
        if 'acceptance' not in row:
            # Legacy in-process owners retain their original lifetime policy.
            registration.require_generation(row['registration_owner'],row['generation_id'])
            _, current = registration._state(row['registration_owner'])
            if digest(current) != row['registration_sha256']:
                raise ValueError('scoped_research_registration_changed')
        elif (row['acceptance'] != _acceptance(row)
                or digest(row['acceptance']) != row['acceptance_sha256']):
            raise ValueError('scoped_research_admitted_source_drift')
        if row.get('retained_origin_sha256'):
            registration._approval(row['retained_approval'])
        return row

    def acceptance(self):
        return deepcopy(self._record()['acceptance'])

    def source(self, market=None):
        row = self._record()
        if market is not None and market != row['market']:
            raise ValueError('research_source_market_not_owned')
        return deepcopy(row['source'])

    def relationship(self, market):
        row = self._record()
        return self._relationship(row, market)

    def _relationship(self, row, market):
        if market != row['market']:
            raise ValueError('research_source_market_not_owned')
        source = row['source']
        result = dict(contract=CONTRACT, market=market, generation_id=row['generation_id'],
            source_generation_id=source['source_generation_id'], subjects=list(row['subjects']),
            outer_source_envelope_sha256=row['outer_sha256'], prepared_source_sha256=row['source_sha256'],
            inner_consumed_source_sha256=digest(source), registration_sha256=row['registration_sha256'],
            subject_sha256={t:digest(dict(stock=source['stocks'][t], prepared=source['prepared'][t]))
                for t in row['subjects']})
        if row.get('exact_research_scope_sha256'):
            result['source_admission_purpose'] = exact.PURPOSE
            result['exact_research_scope_sha256'] = row['exact_research_scope_sha256']
        return result

    def resolve_cohort(self, market):
        """Validate the live record once per check, never cache it across calls."""
        row = self._record()
        relation = self._relationship(row, market)
        return relation, {t:self._subject(row,t,relation) for t in row['subjects']}

    def finalization_limitation_seeds(self, tickers):
        row = self._record()
        return {ticker: self._checked_seed(row, ticker) for ticker in tickers}

    def limitation_seed(self, ticker):
        return self._checked_seed(self._record(), ticker)

    @staticmethod
    def _checked_seed(row, ticker):
        seeds = row.get('limitation_seeds', {})
        source = row['source']
        if (ticker not in seeds or source['prepared'][ticker]['mode'] != 'UNKNOWN_LIMIT'
                or digest(seeds[ticker]) != source['stocks'][ticker]['input_hashes']['local']):
            raise ValueError('scoped_limitation_original_local_seed_binding')
        return deepcopy(seeds[ticker])


def prepare_scoped_research_source(*, registration_owner, **options):
    return _prepare_scoped_source(source_owner=registration_owner, independent=False, **options)


def prepare_exact_research_source(*, research_owner, **options):
    return _prepare_scoped_source(source_owner=research_owner, independent=True, **options)


def readmit_retained_regular_source(*, origin, approval, execution_generation, enabled=False):
    """Re-admit verified old source under a new, model-only live approval.

    No old grant is restored. The new execution chain is constructed by the
    existing subject-input owner, while every collected packet and source-view
    receipt retains its original identity, cut-off and authority limitations.
    """
    from app.services.retained_regular_resume import _record, verify_retained_origin
    from app.services.canonical_monitoring_input import subject_inputs, economic_context
    from scripts import r2b_r2_contract as c
    from scripts.m12da_source_use_contract import model_source_use_projection
    if enabled is not True:
        raise ValueError('retained_resume_source_factory_disabled')
    proof = verify_retained_origin(origin, full_source=True)
    retained = _record(origin)
    decision = registration._approval(approval)
    subjects = tuple(sorted(retained['source']['stocks']))
    if (not isinstance(execution_generation,str) or not execution_generation
            or execution_generation in (proof['original_run_id'],proof['source_generation'])
            or tuple(sorted(decision.subjects)) != subjects
            or decision.routine_us_no_send_source_seconds is not None
            or decision.manual_no_send_source_seconds is not None):
        raise ValueError('retained_resume_fresh_model_only_scope_required')
    source = deepcopy(retained['source'])
    for ticker in subjects:
        stock, previous = source['stocks'][ticker], source['prepared'][ticker]
        verified_owned_packet_view(stock)
        if (previous['mode'] != 'EVIDENCE_BASED' or previous['view_receipt']['raw_source_sha256'] != digest(stock)
                or stock['fresh_run_id'] != proof['source_generation']):
            raise ValueError('retained_resume_only_original_evidence_based_subjects')
        view, authority, receipt = previous['view'], previous['source_authority'], previous['view_receipt']
        cat, sub, chain = subject_inputs(view,authority,receipt,generation=execution_generation)
        core_refs = verified_owned_packet_view(view).core_refs
        metadata = [row for row in sub['decision_evidence'] if row['ref_id'] in core_refs]
        fields = c.policy.frozen_fact_fields(stock['packet'],ticker,metadata)
        observations = c.policy.observations(metadata,chain['authority'],fields)
        mode = c.decision_mode(stock,chain['authority'],observations)
        if mode != previous['mode']:
            raise ValueError('retained_resume_directional_authority_changed')
        core = dict(ticker=ticker,metadata=metadata,authority=chain['authority'],frozen_fact_fields=fields,
            observed_propositions=observations,decision_mode=mode)
        if view.get('contract') == 'fresh-financial-stock-owner-v1':
            permissions = model_source_use_projection(chain['projection'],binding=chain['binding'],
                uses=('CONTEXT','OVERALL_DIRECTION'),source_refs=[row['ref_id'] for row in metadata])
            core['economic_context'] = economic_context(view,dict(decision_evidence=metadata,
                source_use_projection=permissions),{})
            if core['economic_context']['observations']:
                core['business_assessment_version'] = 1
        source['prepared'][ticker] = dict(previous,catalog=cat,subject=sub,initial_chain=chain,core_input=core)
    row = dict(source=source,source_sha256=digest(source),outer_sha256=source['whole_source_sha256'],
        generation_id=execution_generation,pid=os.getpid(),closed=False,market='us',subjects=subjects,
        registration_sha256=proof['registration_sha256'],
        registration_capture_receipt_sha256=proof['registration_capture_sha256'],
        request_plan_sha256=proof['request_plan_sha256'],registration_cutoff=proof['original_child_binding']['cutoff'],
        accepted_at=datetime.now(timezone.utc).isoformat(),retained_origin_sha256=digest(proof),
        retained_approval=approval)
    row['acceptance'] = _acceptance(row)
    row['acceptance_sha256'] = digest(row['acceptance'])
    handle = object.__new__(ScopedPreparedResearchOwner)
    with original._LOCK:
        original._OWNERS[handle] = row
    try:
        relation = handle.relationship('us')
        cutoff = _instant(proof['original_child_binding']['cutoff'])
        security = {ticker:identity for model in proof['models'] if model['stage']=='CORE'
                    for ticker,identity in zip(model['subjects'],model['security_ids'],strict=True)}
        cohort = FrozenCohort(run_id=execution_generation,source_generation=proof['source_generation'],
            assessment_date=source['markets']['us']['packet']['assessment_date'],effective_at=cutoff,cutoff=cutoff,
            subjects=tuple(CohortSubject('us',ticker,security[ticker],cutoff,relation['subject_sha256'][ticker])
                for ticker in subjects),source_owner_bindings=(('us',digest(relation)),),
            feature_scope_sha256=digest(dict(purpose='RETAINED_SOURCE_NEW_MODEL_ONLY_NO_SEND',
                retained_origin_sha256=digest(proof),approval_sha256=digest(decision.model_dump(mode='json')))),
            planning_only=False)
        cohort.verify_source_owner(handle)
        return source,handle,cohort
    except BaseException:
        handle.close()
        raise


def _prepare_scoped_source(*, enabled=False, market, subjects, source_owner, independent,
                                   whole, local_seeds, valuation_contexts, generation, coverage, census,
                                   forward_views=None,allow_partial_evidence=False,execution_generation=None,
                                   mixed_limitations=False):
    if enabled is not True:
        raise ValueError('scoped_research_source_disabled')
    subjects = tuple(sorted(subjects))
    execution_generation=generation if execution_generation is None else execution_generation
    if type(mixed_limitations) is not bool or mixed_limitations and (
            (market != 'us' and (market != 'kr' or independent))
            or allow_partial_evidence is not True or execution_generation == generation):
        raise ValueError('scoped_mixed_limitations_requires_new_selected_us_execution')
    if not isinstance(execution_generation,str) or not execution_generation:
        raise ValueError('scoped_explicit_execution_generation_required')
    if market not in ('us','kr') or not subjects or len(set(subjects)) != len(subjects):
        raise ValueError('scoped_research_exact_subjects_required')
    purpose = whole.get('seed', {}).get('execution_purpose', registration.SCOPE)
    if independent != (purpose == exact.PURPOSE) or independent and len(subjects) != 1:
        raise ValueError('scoped_research_source_purpose_mismatch')
    exact.require_source_generation(source_owner, generation, purpose=purpose)
    document, reg = exact.source_state(source_owner)
    if (reg['market'] != market or not set(subjects) <= set(reg['bindings'])
            or set(whole['packets']) != {market}
            or set(whole['packets'][market]['stocks']) != set(subjects)
            or set(local_seeds) != set(subjects) or set(valuation_contexts) != set(subjects)):
        raise ValueError('scoped_research_registered_source_coverage')
    if independent and local_seeds != {subjects[0]: document}:
        raise ValueError('exact_research_seed_not_admitted')
    projector=project_production_market_context
    if independent and whole.get('seed',{}).get('contract') != 'selected-original-source-run-binding-v1':
        raise ValueError('exact_research_original_selected_market_source_binding_required')
    if whole.get('seed',{}).get('contract')=='selected-original-source-run-binding-v1':
        from app.services.selected_source_composition import project_market,SelectedSourceRunBinding
        binding=SelectedSourceRunBinding.model_validate(whole['seed'])
        if (binding.execution_purpose!=reg['purpose'] or binding.child_id!=generation or binding.market!=market or binding.subjects!=subjects
                or binding.registration_receipt_sha256!=digest(reg)):
            raise ValueError('selected_prepared_source_child_scope')
        projector=project_market
    source = prepare_monitoring_source(whole=whole, local_seeds=local_seeds,
        valuation_contexts=valuation_contexts, generation=execution_generation, coverage=coverage, census=census,
        market_projector=projector,allow_partial_evidence=allow_partial_evidence)
    if market == 'kr':
        from app.services.kr_forward_valuation_context import KrForwardValuationView, calibration_context
        if forward_views is None or set(forward_views) != set(subjects):
            raise ValueError('scoped_research_original_kr_forward_views_required')
        source['forward_views'] = {}
        for ticker in subjects:
            view = KrForwardValuationView.model_validate(forward_views[ticker])
            if (view.native.model_dump(mode='json') != source['stocks'][ticker]['valuation_view']
                    or calibration_context(view) != valuation_contexts[ticker]):
                raise ValueError('scoped_research_kr_forward_calibration_drift')
            source['forward_views'][ticker] = view.model_dump(mode='json')
    elif forward_views:
        raise ValueError('scoped_research_unexpected_kr_forward_views')
    else:
        from app.services.provider_valuation_calibration_context import calibration_context
        if any(calibration_context(source['stocks'][t]['valuation_view']) != valuation_contexts[t] for t in subjects):
            raise ValueError('scoped_research_provider_valuation_calibration_drift')
    for ticker in subjects:
        stock, prepared = source['stocks'][ticker], source['prepared'][ticker]
        verified_owned_packet_view(stock)
        original._require(stock['ticker'] == ticker and stock['market'] == market
            and prepared['mode'] in (('EVIDENCE_BASED','UNKNOWN_LIMIT') if allow_partial_evidence is True else ('EVIDENCE_BASED',))
            and stock['fresh_run_id'] == source['source_generation_id']
            and prepared['initial_chain']['source_generation_id'] == source['source_generation_id']
            and prepared['initial_chain']['execution_generation_id'] == execution_generation
            and prepared['view_receipt']['raw_source_sha256'] == digest(stock), 'original_subject_scope_required')
    limits = tuple(t for t in subjects if source['prepared'][t]['mode'] == 'UNKNOWN_LIMIT') if mixed_limitations else ()
    if market == 'kr' and mixed_limitations:
        from app.services.reported_financial_limitation import bound_quality
        if independent or not any(s.get('financial_state', {}).get('status') == 'STALE_REPORTED_FINANCIAL_LIMITATION'
                                 for s in source['stocks'].values()):
            raise ValueError('scoped_kr_stale_limitation_required')
        for t in limits:
            stock = source['stocks'][t]
            if (stock.get('financial_state', {}).get('status') != 'STALE_REPORTED_FINANCIAL_LIMITATION'
                    or not bound_quality(stock['projection'], stock['quality_view'])):
                raise ValueError('scoped_kr_other_limitation_not_authorized')
    # Admission still requires the original live registration at this instant.
    exact.require_source_generation(source_owner, generation, purpose=purpose)
    if digest(exact.source_state(source_owner)[1]) != digest(reg):
        raise ValueError('scoped_research_registration_changed_during_admission')
    row = dict(source=deepcopy(source), source_sha256=digest(source),
        outer_sha256=digest(whole), generation_id=execution_generation, pid=os.getpid(), closed=False,
        market=market, subjects=subjects, registration_sha256=digest(reg),
        registration_capture_receipt_sha256=digest(reg) if independent else reg['capture_receipt_sha256'],
        request_plan_sha256=whole['seed'].get('request_plan_sha256'),
        registration_cutoff=reg['cutoff'], accepted_at=datetime.now(timezone.utc).isoformat())
    if independent:
        row['exact_research_scope_sha256'] = digest(reg['scope'])
    if limits:
        # The full registration projection is model-invisible and not a subject packet.
        row['limitation_seeds'] = {t: deepcopy(local_seeds[t]) for t in limits}
    row['acceptance'] = _acceptance(row)
    row['acceptance_sha256'] = digest(row['acceptance'])
    handle = object.__new__(ScopedPreparedResearchOwner)
    with original._LOCK:
        original._OWNERS[handle] = row
    relation = handle.relationship(market)
    cutoffs = {_instant(source['stocks'][t]['packet']['generated_at']) for t in subjects}
    if len(cutoffs) != 1:
        handle.close()
        raise ValueError('scoped_research_inconsistent_stock_cutoffs')
    cutoff = cutoffs.pop()
    try:
        cohort = FrozenCohort(run_id=execution_generation, source_generation=source['source_generation_id'],
            assessment_date=source['markets'][market]['packet']['assessment_date'], effective_at=cutoff, cutoff=cutoff,
            subjects=tuple(CohortSubject(market,t,reg['bindings'][t]['security_id'],cutoff,
                relation['subject_sha256'][t]) for t in subjects),
            source_owner_bindings=((market,digest(relation)),), feature_scope_sha256=digest(dict(
                purpose=CONTRACT, market=market, subjects=subjects, registration_sha256=digest(reg))), planning_only=False,
            limitation_subjects=limits)
        cohort.verify_source_owner(handle)
        for ticker in limits:
            handle.limitation_seed(ticker)
    except Exception:
        handle.close()
        raise
    return source, handle, cohort
