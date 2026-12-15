"""Fresh raw acquisition -> comparison/quality/valuation -> existing stock view."""

from copy import deepcopy
from datetime import date, datetime
import json

from app.services import bounded_financial_stock_owner as financial
from app.services.canonical_business_quality_owner import derive_fresh
from app.services.cross_market_decision_engine_service import build_decision_evidence_packet
from app.services.current_fresh_valuation import derive_current_valuation
from app.services.direction_timing_ownership_service import build_owned_evidence_packet
from app.services.fresh_source_run_contract import reject_current_carryin, validate_local_seed
from app.services.packet_owned_technical_context_service import PacketOwnedTechnicalContext
from app.services.unified_snapshot_contract import digest, encoded
from app.services.unified_stock_owner import assemble_stock


class BusinessMandatorySourceIncomplete(ValueError):
    """Carry source identifiers without exposing numeric values or raw payloads."""

    code = 'business_mandatory_source_incomplete'

    def __init__(self, *, market, ticker, mandatory_missing, unregistered_fields):
        missing = sorted(set(mandatory_missing))
        self.source_context = dict(market=market, ticker=ticker, mandatory_missing=missing,
            unregistered_fields=[dict(fact_id=fact_id, field_path=field_path)
                for fact_id, field_path in sorted({(row['fact_id'], row['field_path'])
                    for row in unregistered_fields})])
        super().__init__(self.code + ':' + ','.join(missing))


def _derive_fresh_with_admission_diagnostic(*, projection, facts, fp, run_id,
                                             source_ticker, bridge, source_plan):
    """Preserve the exact quality gate; enrich its specific STOP for the existing recorder.

    No Source re-approval, missing comparison imputation or direction grant.
    Only the known owner-output error is translated; custody/identity errors
    and unexpected exceptions retain their original behavior.
    """
    from app.services.canonical_business_quality_owner import MISSING
    try:
        return derive_fresh(projection=projection, facts=facts, ticker=fp['ticker'],
            security_id=fp['security']['canonical_security_id'], run_id=run_id,
            source_ticker=source_ticker, bridge=bridge)
    except ValueError as exc:
        if exc.args != (MISSING,):
            raise
        freshness = projection.get('freshness') or {}
        applicability = projection.get('comparison_applicability') or {}
        period = freshness.get('latest_full_period')
        age = None
        age_as_of = None
        # Use the selected financial plan, including its own market for a
        # verified underlying-issuer bridge. Never infer the market from ticker.
        try:
            from app.services.bounded_financial_projection import financial_reporting_age_date
            age_as_of = financial_reporting_age_date(market=source_plan['market'],
                cutoff=datetime.fromisoformat(source_plan['cutoff']))
            age = (age_as_of - date.fromisoformat(period)).days
        except (ValueError, TypeError, KeyError):
            pass
        details = dict(owner_error=MISSING, source_ticker=source_ticker,
            source_market=source_plan.get('market'), source_cutoff=source_plan.get('cutoff'),
            period_age_as_of=age_as_of.isoformat() if age_as_of is not None else None,
            period_age_basis='SOURCE_MARKET_LOCAL_DATE',
            full_financial_freshness=freshness.get('full_financial_freshness'),
            latest_full_period=period, latest_full_filing_date=freshness.get('latest_full_filing_date'),
            cutoff=fp.get('cutoff'), period_age_days=age,
            comparison_applicability=applicability.get('state'),
            facts_count=len(facts), quality_bundles_count=len(projection.get('quality_bundles', ())),
            bridge_present=bool(bridge),
            stale_denial_present=any(row.get('reason') == 'EXISTING_FINANCIAL_FRESHNESS_STALE'
                                    for row in projection.get('denials', ())),
            latest_selected_period_unavailable=bool(projection.get('latest_selected_period_unavailable')))
        error = BusinessMandatorySourceIncomplete(market=fp['market'], ticker=fp['ticker'],
            mandatory_missing=[MISSING], unregistered_fields=[])
        error.source_context['business_quality_admission'] = details
        raise error from exc


def assemble_onboarding_financial_stock(*, financial_inputs, stock_metadata, generated_at,
                                       technical_context=None):
    """Original raw financial owners for onboarding, without an operating Source.

    Identity/Thesis metadata is not a fact producer. Only replayed financial
    comparisons enter the catalog; normal Source registration remains separate.
    """
    from app.services.selected_financial_owner import select, validate
    from app.services.reported_business_projection import _BUILDER_PERMIT, issue

    fin = dict(financial_inputs)
    allowed = {'plan', 'acquisition', 'directory', 'receipts', 'field_semantics',
               'issuer_business', 'statement_basis_policy', 'basis_execution_generation',
               'current_financial_parent', 'current_purpose_intake'}
    if set(fin) - allowed:
        raise ValueError('fresh_financial_input_owner_unrecognized')
    plan = fin['plan']
    reject_current_carryin(plan)
    if (fin.get('statement_basis_policy') is not None
            and fin.get('basis_execution_generation') != plan['run_id']):
        raise ValueError('fresh_statement_basis_execution_generation_mismatch')
    if (set(stock_metadata) != {'ticker', 'company_name', 'thesis_version', 'thesis'}
            or stock_metadata['ticker'] != plan['ticker']):
        raise ValueError('onboarding_financial_metadata_not_fact_catalog')
    projected = datetime.fromisoformat(generated_at)
    started = datetime.fromisoformat(plan['cutoff'])
    if projected.utcoffset() is None or started.utcoffset() is None or projected < started:
        raise ValueError('onboarding_financial_generation_time_mismatch')
    for receipt in fin['receipts']:
        begin, end = (datetime.fromisoformat(receipt[key]) for key in ('started_at', 'finished_at'))
        if begin.utcoffset() is None or end.utcoffset() is None or not started <= begin <= end <= projected:
            raise ValueError('onboarding_financial_receipt_outside_generation')
    options = {key: fin[key] for key in ('field_semantics', 'statement_basis_policy',
        'basis_execution_generation', 'current_purpose_intake') if key in fin}
    if fin.get('current_financial_parent') is not None:
        from app.services.current_financial_purpose_intake import project_current
        projection = project_current(fin['current_financial_parent'], plan=plan,
            acquisition=fin['acquisition'], directory=fin['directory'], receipts=fin['receipts'], **options)
    else:
        projection = financial.project(plan, fin['acquisition'], fin['directory'], fin['receipts'], **options)
    facts, denied = financial.reported_comparisons(plan, projection)
    bridge = origin = None
    if fin.get('issuer_business') is not None:
        if facts:
            raise ValueError('issuer_business_native_comparison_already_owned')
        bridge, facts, origin = financial._issuer_business_facts(plan, fin['issuer_business'])
    selected = select(plan=plan, acquisition=fin['acquisition'], projection=projection, facts=facts,
        bridge=bridge, origin=origin, legacy_issuer_inputs=fin.get('issuer_business'),
        current_financial_parent=fin.get('current_financial_parent'),
        current_purpose_intake=fin.get('current_purpose_intake'))
    field_state = selected['field_completeness']
    if (not facts or denied or (field_state and not field_state['partial_field_consumption_allowed'])
            or projection.get('acquisition_denial_reconciliation', {}).get(
                'effective_denials', fin['acquisition'].get('denials', []))):
        raise ValueError('onboarding_typed_financial_source_unavailable')
    # Non-direct issuer projections retain the original issuer-only limitations.
    source_projection = origin['projection'] if origin is not None else projection
    source_ticker = bridge['underlying_ticker'] if bridge is not None else plan['ticker']
    validate(selected, projection=source_projection, facts=facts, bridge=bridge,
        current_financial_parent=fin.get('current_financial_parent'),
        current_purpose_intake=fin.get('current_purpose_intake'))
    quality = derive_fresh(projection=source_projection, facts=facts, ticker=plan['ticker'],
        security_id=plan['security']['canonical_security_id'], run_id=plan['run_id'],
        source_ticker=source_ticker, bridge=bridge)
    if quality['receipt']['state'] == 'unknown':
        raise ValueError('onboarding_financial_quality_unknown')
    stock = deepcopy(stock_metadata)
    if technical_context is not None:
        if (type(technical_context) is not PacketOwnedTechnicalContext
                or technical_context.ticker != plan['ticker'] or technical_context.market != plan['market']
                or datetime.fromisoformat(technical_context.as_of) > projected):
            raise ValueError('onboarding_technical_context_identity_or_time_mismatch')
        stock['technical_context'] = technical_context.model_dump(mode='json')
    stock['fact_catalog'] = deepcopy(facts)
    if quality['fact'] is not None:
        stock['fact_catalog'].append(quality['fact'])
    stock['numeric_registry'] = financial.build_shadow_numeric_registry(stock['fact_catalog'])
    if any(not row['registered'] for row in stock['numeric_registry']):
        raise ValueError('onboarding_financial_numeric_registry_unregistered')
    packet = dict(packet_id=plan['run_id']+':onboarding', market=plan['market'],
        generated_at=generated_at, assessment_date=projected.date().isoformat(), stocks=[stock],
        source_time_domains=dict(scope='ONBOARDING_FINANCIAL_EVIDENCE_NOT_OPERATING_SOURCE',
            run_id=plan['run_id'], started_at=plan['cutoff'], financial_plan_sha256=digest(plan),
            business_window=dict(run_id=plan['run_id'], collection_started_at=plan['cutoff'],
                source_query_cutoff=generated_at, business_availability_cutoff=generated_at)))
    stock['reported_business_projection'] = issue(stock=stock, packet=packet, facts=facts,
        plan=plan, acquisition=fin['acquisition'], projection=source_projection, selected_owner=selected,
        quality=quality, bridge=bridge, financial_inputs=fin, _permit=_BUILDER_PERMIT)
    evidence = build_decision_evidence_packet(packet=packet, stock=stock)
    owned = build_owned_evidence_packet(evidence, stock=stock)
    return dict(packet=packet, evidence_packet=evidence.model_dump(mode='json'),
        ownership=owned.model_dump(mode='json'), projection=projection, selected_financial_owner=selected,
        status='PASS', production_dispatch_enabled=False, operating_source_granted=False)


def fresh_stock_baseline(technical_inputs, *, observation_sources=None):
    """Canonical JSON order at the opt-in fresh boundary, not legacy outputs.

    Component traversal and subsequent numeric-registry traversal emit binding
    arrays. Canonicalize objects at both boundaries so stored issuer-bridge
    baselines replay identically. Source arrays keep their economic order.
    """
    tech = dict(technical_inputs)
    if tech.get('financial') is not None or tech.get('event_source') is not None:
        raise ValueError('fresh_stock_no_parent_mutable_input')
    tech.update(financial=None, fresh_financial_pending=True,
                components=json.loads(encoded(tech['components'])))
    return json.loads(encoded(assemble_stock(**tech, observation_sources=observation_sources)))


def assemble_fresh_stock(*, technical_inputs, financial_inputs, valuation_inputs=None, event_inputs=None, retained_history=None,
                         source_window=None, reported_comparison_context=False, reported_comparison_business=False,
                         filing_close_inputs=None):
    """Rebuild all owners; never accept a caller's prebuilt stock or quality."""
    if type(reported_comparison_business) is not bool:
        raise ValueError('business_opt_in_requires_boolean')
    tech, fin = dict(technical_inputs), dict(financial_inputs)
    if set(fin) - {'plan', 'acquisition', 'directory', 'receipts', 'field_semantics', 'issuer_business',
                   'statement_basis_policy', 'basis_execution_generation',
                   'current_financial_parent', 'current_purpose_intake'}:
        raise ValueError('fresh_financial_input_owner_unrecognized')
    plan, fp = tech['plan'], fin['plan']
    if (fin.get('statement_basis_policy') is not None
            and fin.get('basis_execution_generation') != fp['run_id']):
        raise ValueError('fresh_statement_basis_execution_generation_mismatch')
    window = None
    if source_window is not None or event_inputs is not None:
        from app.services.fresh_event_carrier import EventRunWindow
        window = EventRunWindow.model_validate(source_window or event_inputs['window'])
        if (window.run_id != plan.run_id or window.collection_started_at != plan.frozen_at
                or event_inputs is not None and window != EventRunWindow.model_validate(event_inputs['window'])):
            raise ValueError('fresh_business_window_generation_mismatch')
    if reported_comparison_business and window is None:
        raise ValueError('business_explicit_availability_window_required')
    validate_local_seed(tech['local_seed'])
    reject_current_carryin(fp)
    if (fp['run_id'] != plan.run_id or fp['cutoff'] != plan.frozen_at.isoformat()
            or fp['ticker'] != tech['ticker'] or fp.get('retained_subjects')):
        raise ValueError('fresh_financial_stock_generation_mismatch')
    if tech.get('financial') is not None or tech.get('event_source') is not None:
        raise ValueError('fresh_stock_no_parent_mutable_input')
    tech.update(financial=None, fresh_financial_pending=True)
    if tech['expected_hashes']['financial'] != digest(None):
        raise ValueError('fresh_stock_pending_financial_identity_mismatch')
    # Financial receipts bind immutable raw responses and request plans in the
    # existing projector. Additionally enforce availability in this generation.
    for receipt in fin['receipts']:
        times = [datetime.fromisoformat(receipt[key]) for key in ('started_at', 'finished_at')]
        if ('retained_sec_origin' in receipt or 'retained_dart_origin' in receipt):
            from app.services.sealed_financial_reader import verify_retained_financial_use
            selected_at = verify_retained_financial_use(fp,fin['directory'],receipt)
            if not times[0] <= times[1] < plan.frozen_at <= selected_at:
                raise ValueError('fresh_retained_sec_selection_time_mismatch')
        elif any(at.utcoffset() is None for at in times) or not plan.frozen_at <= times[0] <= times[1]:
            raise ValueError('fresh_financial_receipt_predates_generation')
        else:
            selected_at = times[1]
        if window is not None and selected_at > window.business_availability_cutoff:
            raise ValueError('financial_response_after_business_availability')
    if window is not None:
        for receipt in tech['receipts'].values():
            if datetime.fromisoformat(receipt['completed_at']) > window.business_availability_cutoff:
                raise ValueError('technical_response_after_business_availability')
    observation_sources = {}
    baseline = fresh_stock_baseline(tech, observation_sources=observation_sources)
    result = financial.assemble(baseline=baseline, local_seed=tech['local_seed'],
        kr_stock_flow_source=tech.get('kr_stock_flow_source'), **fin)
    facts = [f for f in result['packet']['stocks'][0]['fact_catalog']
             if 'canonical:' + f['fact_id'] in result['comparative_fact_refs']]
    bridge = result.get('issuer_business_bridge')
    if bridge:
        # Native source must itself be reassembled, not a previously stored
        # bridge output. Both plans and source receipt epochs are bound above.
        source_inputs = fin['issuer_business']['source_inputs']
        if (source_inputs['plan']['run_id'] != plan.run_id
                or source_inputs['plan']['cutoff'] != plan.frozen_at.isoformat()):
            raise ValueError('fresh_bridge_source_generation_mismatch')
        for receipt in source_inputs['receipts']:
            start, end = (datetime.fromisoformat(receipt[k]) for k in ('started_at', 'finished_at'))
            if start.utcoffset() is None or end.utcoffset() is None or not plan.frozen_at <= start <= end:
                raise ValueError('fresh_bridge_source_receipt_predates_generation')
            if window is not None and end > window.business_availability_cutoff:
                raise ValueError('bridge_response_after_business_availability')
        source_result = financial.replay_issuer_source(source_inputs, target_plan=fp)
        projection = source_result['projection']
        source_ticker = source_inputs['plan']['ticker']
    else:
        projection, source_ticker = result['projection'], fp['ticker']
    from app.services.selected_financial_owner import validate as validate_selected_owner
    selected_owner = validate_selected_owner(result['selected_financial_owner'],
        projection=projection, facts=facts, bridge=bridge,
        current_financial_parent=fin.get('current_financial_parent'), current_purpose_intake=fin.get('current_purpose_intake'))
    quality = _derive_fresh_with_admission_diagnostic(projection=projection, facts=facts,
        fp=fp, run_id=plan.run_id, source_ticker=source_ticker, bridge=bridge,
        source_plan=source_inputs['plan'] if bridge else fp)
    from app.services.reported_financial_limitation import bound_quality
    stale_limitation = bound_quality(projection, quality)
    if stale_limitation is not None and (bridge or facts or result['acquisition_denials']):
        raise ValueError('stale_financial_owner_scope_unverified')
    packet = deepcopy(result['packet'])
    if window is not None:
        packet.update(generated_at=window.business_availability_cutoff.isoformat(),
                      assessment_date=window.business_availability_cutoff.date().isoformat())
    stock = packet['stocks'][0]
    context_facts = []
    if quality['fact'] is not None:
        stock['fact_catalog'].append(quality['fact'])
    else:
        context_facts = _current_context_facts(projection, quality['receipt'])
        stock['fact_catalog'].extend(context_facts)
    event = None
    if event_inputs is not None:
        from app.services.fresh_event_carrier import replay_carrier
        event = replay_carrier(event_inputs, plan=plan, ticker=fp['ticker'],
            security=fp['security'], policy=tech['policy'])
        cutoff = event['receipt']['window']['business_availability_cutoff']
        if any(datetime.fromisoformat(r.get('selected_at',r['finished_at'])) > datetime.fromisoformat(cutoff)
               for r in fin['receipts']):
            raise ValueError('financial_response_after_business_availability')
        stock['evidence'] = event['evidence']
        stock['fact_catalog'].extend(event['facts'])
        packet.update(generated_at=cutoff, assessment_date=cutoff[:10])
    stock['numeric_registry'] = financial.build_shadow_numeric_registry(stock['fact_catalog'])
    # Issuer business bridges deliberately cannot supply a security denominator.
    valuation_projection = result['projection']
    # usa20590 is itself a raw completed close, not adjusted/weekly equivalence.
    price_binding = (None if tech.get('completed_close_source') is not None or tech.get('completed_price_source') is not None else
        _unadjusted_price_binding(tech, stock['current_price_context']))
    if valuation_inputs is not None and (valuation_inputs['run_started_at'] != plan.frozen_at
            or valuation_inputs['policy'] != tech['policy']):
        raise ValueError('fresh_valuation_generation_policy_mismatch')
    if valuation_inputs is not None and window is not None and valuation_inputs['cutoff'] > window.business_availability_cutoff:
        raise ValueError('valuation_window_after_business_availability')
    from app.services.filing_per_share import weekly_price_basis
    valuation = derive_current_valuation(ticker=fp['ticker'], run_id=plan.run_id,
        security=fp['security'], price=stock['current_price_context'], projection=valuation_projection,
        price_basis_series=weekly_price_basis(tech, filing_close=filing_close_inputs),
        retained_history=retained_history,
        issuer_bridge=bridge, native_input=valuation_inputs, unadjusted_price_binding=price_binding,
        denominator_source_inputs=fin,
        **(dict(stale_selected_financial_owner=selected_owner,
                stale_current_financial_parent=fin.get('current_financial_parent'),
                stale_current_purpose_intake=fin.get('current_purpose_intake')) if stale_limitation else {}),
        price_state=(None if baseline.get('completed_bar_reference_price',{}).get('availability')=='AVAILABLE'
            else baseline.get('current_price_state')))
    valuation_denial = 'ISSUER_BRIDGE_HAS_NO_SECURITY_VALUATION_AUTHORITY' if bridge else None
    stock['current_valuation_view'] = valuation.model_dump(mode='json')
    stock['current_valuation_denial'] = valuation_denial
    evidence = build_decision_evidence_packet(packet=packet, stock=stock,
        technical_context=PacketOwnedTechnicalContext.model_validate(stock['technical_context']))
    owned = build_owned_evidence_packet(evidence, stock=stock)
    qref = quality['receipt']['canonical_ref']
    if qref is not None and qref not in {r.ref_id for r in evidence.evidence}:
        raise ValueError('fresh_quality_typed_ref_missing')
    missing = list(result['mandatory_missing'])
    source_absent = (projection.get('source_completeness', {}).get('state') ==
        'FORMAL_FINANCIAL_SOURCE_COMPLETE_NO_QUALIFIED_FIELD' and
        quality['receipt'].get('comparison_applicability', {}).get('source_completeness_sha256') ==
        projection.get('source_completeness', {}).get('receipt_sha256'))
    if context_facts or (event and event['facts']) or source_absent or stale_limitation is not None:
        missing = [m for m in missing if m != 'observed_business_union:eligible_reported_financial_or_event']
    if result['acquisition_denials']:
        missing.append('fresh_financial_acquisition:source_denied')
    if quality['receipt']['state'] == 'unknown':
        missing.append('fresh_financial_quality:' + quality['receipt']['state'])
    packet['source_time_domains'] = dict(scope='FRESH_CURRENT_RUN', run_id=plan.run_id,
        started_at=plan.frozen_at.isoformat(), financial_plan_sha256=digest(fp))
    if window is not None:
        packet['source_time_domains']['business_window'] = window.model_dump(mode='json')
    if event:
        packet['source_time_domains'].update(event_window=event['receipt']['window'],
            event_acquisition_class=event['receipt']['acquisition_class'])
    if tech.get('completed_close_source') is not None:
        price_owner = baseline['completed_session_current_price']
        packet['source_time_domains'].update(scope='INHERITED_SOURCE_WITH_DECLARED_COMPLETED_CLOSE_SUPPLEMENT',
            completed_close_supplement=dict(generation_id=price_owner['supplement_generation_id'],
                requested_at=price_owner['supplement_requested_at'],
                target_session=price_owner['target_session'],
                source_sha256=price_owner['supplement_source_sha256']))
    # Packet metadata participates in the evidence identity, so build it only
    # after all deterministic source owners have completed.
    if reported_comparison_context:
        from app.services.reported_comparison_context import _BUILDER_PERMIT, issue_context
        stock['reported_comparison_context'] = issue_context(
            stock=stock, packet=packet, facts=facts, plan=fp, projection=projection,
            selected_owner=selected_owner, receipts=fin['receipts'], financial_inputs=fin,
            _permit=_BUILDER_PERMIT)
    if reported_comparison_business:
        if missing:
            raise BusinessMandatorySourceIncomplete(market=fp['market'], ticker=fp['ticker'],
                mandatory_missing=missing,
                unregistered_fields=result['numeric_registry_unregistered'])
        if stale_limitation is None and not bridge and fin.get('current_financial_parent') is None:
            from app.services.bounded_financial_projection import reported_context_fields
            supplemental = reported_context_fields(fp, fin['acquisition'], fin['directory'], fin['receipts'],
                expected_projection=projection, extended_sec_fields=True, business_analysis_fields=True,
                availability_cutoff=window.business_availability_cutoff,
                project_options={k:fin[k]
                    for k in ('field_semantics','statement_basis_policy','basis_execution_generation',
                              'current_purpose_intake') if k in fin})
            fields = [r for r in supplemental['fields'] if r['context_eligible'] and not r['quality_errors']]
            if fields:
                # Included in the existing stock binding, outside directional facts and valuation.
                stock['reported_absolute_context_fields'] = fields
            if fp['provider'] == 'sec_edgar':
                from app.services.sec_per_share_business_context import CONTRACT as PER_SHARE_CONTEXT, METRICS as PER_SHARE_METRICS
                diagnostics = dict(contract=PER_SHARE_CONTEXT, ticker=fp['ticker'], issuer=fp['issuer'],
                    original_projection_sha256=digest(projection), financial_plan_sha256=digest(fp),
                    denied=[r for r in supplemental['denied'] if r['metric'] in PER_SHARE_METRICS])
                stock['reported_per_share_context_limits'] = dict(diagnostics, receipt_sha256=digest(diagnostics))
            if supplemental.get('documentary_cash_flow', {}).get('observations'):
                stock['reported_cash_flow_context'] = supplemental['documentary_cash_flow']
        if bridge and source_inputs['plan']['provider'] == 'opendart' and source_inputs['acquisition'].get('dart_report'):
            from app.services.bounded_financial_projection import dart_cash_flow_context
            cash_flow = dart_cash_flow_context(source_inputs['plan'], source_inputs['acquisition'],
                source_inputs['directory'], source_inputs['receipts'],
                availability_cutoff=window.business_availability_cutoff)
            if cash_flow['observations']:
                stock['reported_cash_flow_context'] = dict(cash_flow, issuer_bridge=dict(
                    legal_issuer_id=bridge['legal_issuer_id'], receipt_sha256=bridge['receipt_sha256'],
                    scope='issuer_business_only'))
        if stale_limitation is None and not bridge and fp['provider'] in ('sec_edgar', 'opendart'):
            from app.services.bounded_financial_projection import reported_filing_context
            diagnostic = {}
            filings = reported_filing_context(fp, fin['acquisition'], fin['directory'], fin['receipts'],
                                              report_diagnostic=diagnostic)
            if diagnostic:
                stock['dart_business_context_unavailable'] = diagnostic
            if filings:
                stock['reported_filing_context'] = filings
        from app.services.reported_business_projection import _BUILDER_PERMIT, issue
        stock['reported_business_projection'] = issue(stock=stock, packet=packet, facts=facts,
            plan=fp, acquisition=fin['acquisition'], projection=projection, selected_owner=selected_owner,
            quality=quality, bridge=bridge, financial_inputs=fin, _permit=_BUILDER_PERMIT)
    evidence = build_decision_evidence_packet(packet=packet, stock=stock,
        technical_context=PacketOwnedTechnicalContext.model_validate(stock['technical_context']))
    owned = build_owned_evidence_packet(evidence, stock=stock)
    graph = {**baseline['source_graph'], **result['financial_source_graph']}
    if quality['fact'] is not None:
        graph[quality['fact']['fact_id']] = dict(fact_sha256=digest(quality['fact']),
                 ticker=fp['ticker'], source='current_financial_quality',
                 receipt_sha256=quality['receipt']['receipt_sha256'])
    for fact in context_facts:
        graph[fact['fact_id']] = dict(fact_sha256=digest(fact), ticker=fp['ticker'],
            source='reported_absolute_context', projection_sha256=digest(projection),
            receipt_sha256=quality['receipt']['receipt_sha256'])
    for fact in (event or {}).get('facts', []):
        graph[fact['fact_id']] = dict(fact_sha256=digest(fact), ticker=fp['ticker'],
            source='source_owned_event_context', event_receipt_sha256=event['receipt']['receipt_sha256'],
            acquisition_class=event['receipt']['acquisition_class'])
    input_hashes = {**result['input_hashes'], 'technical_owner': digest(baseline),
                   'local': baseline['input_hashes']['local'],
                   'selected_financial_owner': selected_owner['envelope_sha256'],
                   'quality': digest(quality), 'valuation': digest(stock['current_valuation_view'])}
    if event:
        input_hashes['events'] = digest(event)
    native_denial = {}
    if valuation_inputs and valuation_inputs.get('contract') == 'provider-native-valuation-unavailable-v1':
        native_denial = {k: valuation_inputs[k] for k in
            ('contract', 'run_id', 'security_sha256', 'reason', 'acquisition_binding')}
        native_denial.update(started_at=valuation_inputs['run_started_at'].isoformat(),
                            cutoff=valuation_inputs['cutoff'].isoformat())
    return {**result, 'contract': 'fresh-financial-stock-owner-v1',
        'status': 'BLOCKED' if missing else 'PASS', 'mandatory_missing': sorted(set(missing)),
        'packet': packet, 'packet_sha256': digest(packet) if not missing else None,
        'diagnostic_packet_sha256': digest(packet), 'evidence_packet': evidence.model_dump(mode='json'),
        'ownership': owned.model_dump(mode='json'), 'source_graph': graph,
        'component_binding': baseline['component_binding'],
        **({'chart_observation_sources': observation_sources} if observation_sources.get('frames') else {}),
        'completed_session_current_price': baseline.get('completed_session_current_price'),
        **({'current_price_state': baseline['current_price_state']} if 'current_price_state' in baseline else {}),
        **({'completed_bar_reference_price': baseline['completed_bar_reference_price']} if 'completed_bar_reference_price' in baseline else {}),
        'financial_state': dict(status=('STALE_REPORTED_FINANCIAL_LIMITATION' if stale_limitation else
            'FORMAL_FINANCIAL_SOURCE_COMPLETE_NO_QUALIFIED_FIELD' if source_absent else 'FRESH_SELECTED_SOURCE'),
            quality=quality['receipt']['state'],
            denials=(result['acquisition_denials'] + [dict(field='all', reason=stale_limitation['reason'],
                selected_period=stale_limitation['selected_period'], filing_date=stale_limitation['filing_date'],
                market_date=stale_limitation['market_date'], age_days=stale_limitation['age_days'],
                cadence_days=stale_limitation['cadence_days'], limitation_sha256=stale_limitation['receipt_sha256'])]
                if stale_limitation else result['acquisition_denials']),
            receipt_sha256=quality['receipt']['receipt_sha256']),
        'numeric_registry_graph': [dict(fact_id=r['fact_id'], field_path=r['field_path'],
            registry_entry_sha256=digest(r), source_node_sha256=digest(graph[r['fact_id']]))
            for r in stock['numeric_registry']],
        'evidence_reference_graph': {r.ref_id: dict(ticker=fp['ticker'], source_ref=r.source_ref,
            evidence_sha256=digest(r.model_dump(mode='json')), input_hashes=input_hashes)
            for r in evidence.evidence},
        'quality_view': quality, 'valuation_view': stock['current_valuation_view'],
        **({'provider_valuation_denial': native_denial} if native_denial else {}),
        'preopen_source': _preopen_source(fp, fin['acquisition'], fin['receipts']),
        'observed_business_cardinality': result['observed_business_cardinality'] + len(context_facts) + len((event or {}).get('facts', [])),
        **(dict(event_view=event, event_fact_refs=['canonical:' + f['fact_id'] for f in event['facts']]) if event else {}),
        'context_fact_refs': ['canonical:' + f['fact_id'] for f in context_facts],
        'input_hashes': input_hashes,
        'fresh_run_id': plan.run_id, 'complete_source_adapter_qualified': False}


def _preopen_source(financial_plan, acquisition, receipts):
    """Project the verified identity and discovery receipts, independently of model use."""
    security = financial_plan['security']
    fields = ('ticker', 'canonical_security_id', 'canonical_company_id', 'exchange', 'country',
        'company_name', 'legal_name', 'cik', 'corp_code', 'security_type', 'share_class',
        'aliases', 'search_aliases', 'known_products', 'known_brands', 'known_subsidiaries',
        'identity_provider', 'identity_quality')
    value = dict(security={field: security[field] for field in fields if field in security},
                 event_watermarks={})
    provider = financial_plan['provider']
    if provider not in {'sec_edgar', 'opendart'}:
        return value
    discovery = [r for r in receipts if r.get('stage') == 'discovery'
                 and not r.get('failure_class') and 'retained_sec_origin' not in r]
    if discovery:
        identifier = 'accessionNumber' if provider == 'sec_edgar' else 'receipt_no'
        ids = sorted({row[identifier] for row in acquisition.get('selected_filings', ())
                      if row.get(identifier)})
        value['event_watermarks'][provider] = dict(status='CHECKED', ids=ids,
            requested_at=min((r['started_at'] for r in discovery), key=datetime.fromisoformat),
            received_at=max((r['finished_at'] for r in discovery), key=datetime.fromisoformat),
            source_query_cutoff=financial_plan['cutoff'],
            lookback_start=financial_plan.get('begin'),
            coverage='RECENT_SUBMISSIONS' if provider == 'sec_edgar' else 'PERIODIC_FINANCIAL_FILINGS',
            source_receipt_sha256=digest(discovery))
    return value


def _current_context_facts(projection, receipt):
    """Keep absolute reported values in the existing earnings fact family."""
    fields = projection['fields']
    if not fields and receipt.get('comparison_applicability', {}).get('financial_staleness_sha256'):
        from app.services.reported_financial_limitation import bound_quality
        if not bound_quality(projection, {'fact': None, 'receipt': receipt}):
            raise ValueError('stale_financial_context_binding_required')
        return []
    if not fields and receipt.get('comparison_applicability', {}).get('source_completeness_sha256'):
        return []
    periods = {r['period_end'] for r in fields}
    if len(periods) != 1:
        raise ValueError('fresh_context_period_ambiguous')
    period = next(iter(periods))
    return [dict(fact_id='earnings:' + period, fact_type='earnings', as_of_date=period,
        ticker=fields[0]['ticker'], source='reported_absolute_context',
        fields={'period': period, **{r['metric']: {'value': r['value'], 'currency': r['currency']}
                                    for r in fields}},
        source_occurrences=deepcopy(fields), prose_eligible=True, interpretation_eligible=False,
        comparison_applicability_sha256=receipt['comparison_applicability']['receipt_sha256'],
        directional_use_allowed=False)]


def _unadjusted_price_binding(technical, quote):
    matches = [r for r in technical['receipts'].values()
               if r['entry']['role'] == 'unadjusted_weekly_valuation' and r['status'] == 'CAPTURED']
    if len(matches) != 1:
        return None
    receipt = matches[0]
    rows = json.loads(technical['artifacts'][receipt['normalized_artifact']])
    if (not rows or rows[-1]['date'] != quote['as_of_date']
            or rows[-1]['close'] != quote['current_price'] or receipt['entry']['adjusted'] is not False):
        return None
    return dict(contract='fresh-unadjusted-price-equivalence-v1', ticker=technical['ticker'],
        run_id=technical['plan'].run_id, price=rows[-1]['close'], as_of_date=rows[-1]['date'],
        adjusted=False, quote_sha256=digest(quote), source_sha256=receipt['normalized_sha256'],
        receipt_sha256=digest(receipt))
