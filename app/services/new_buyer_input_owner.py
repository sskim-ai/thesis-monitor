"""Explicit default-OFF adapter from accepted B inputs to B2-only shadow requests.

Inputs must be accepted, frozen Core/A/B artifacts from the caller's run. This
module cannot acquire sources, invoke a model, persist an assessment or deliver.
"""
from copy import deepcopy
from app.services.entry_candidate_basis import assess_entry_candidates, selected_entry_scenario
from app.services.entry_candidate_basis import statement as _statement  # noqa: F401 - renderer re-export
from app.services.provider_valuation_calibration_context import parse_context
from app.services.provider_native_valuation_snapshot import (
    ProviderNativeForwardValuationSnapshot, ProviderNativeValuationSnapshot,
)
from app.services.unified_snapshot_contract import digest
from app.services import new_buyer_base_contract as contract
from scripts.m12da_source_use_contract import canonical_source_metadata_sha256
from scripts.m12cs_r1_provider_schema import (
    project_provider_wire_schema, scan_provider_structured_output_schema,
)


def _unique(rows, field):
    values = {row[field]: row for row in rows}
    if len(values) != len(rows):
        raise ValueError('shadow_duplicate_evidence_identity')
    return values


def qualified_facts(context, ticker, generation, *, valuation_view=None, forward_view=None):
    vc = context['valuation_context']
    parse_context(vc)
    if (vc['ticker'] != ticker or vc['run_id'] != generation
            or vc['overall_direction_use'] is not False or 'NEW_BUYER' not in vc['allowed_axes']):
        raise ValueError('shadow_valuation_current_identity_or_permission')
    facts = {}
    for row in vc['metric_states']:
        ref = row['fact_ref']
        if ref is None or row['metric'] not in ('PER', 'PBR', 'FORWARD_PE', 'CURRENT_FY1_FPER'):
            continue
        fact, registry = (vc['facts'][ref][name] for name in ('fact', 'registry'))
        if (fact['ticker'] != ticker or fact['fact_id'] != ref
                or fact['overall_direction_use'] is not False
                or registry['registered'] is not True or registry['unit'] != 'x'
                or contract.number(row['value']) is None):
            raise ValueError('shadow_valuation_fact_binding')
        native = fact.get('provider_snapshot')
        if native:
            cls = (ProviderNativeForwardValuationSnapshot if row['metric'] == 'FORWARD_PE'
                   else ProviderNativeValuationSnapshot)
            parsed = cls.model_validate(native)
            if (not parsed.display_eligible or not parsed.new_buyer_valuation_context_eligible
                    or parsed.canonical_security_id != vc['security_id']
                    or parsed.run_id != generation
                    or parsed.requested_security_id != ticker or parsed.returned_security_id != ticker
                    or parsed.snapshot_sha256 != row['snapshot_sha256']
                    or parsed.state != row['state'] or parsed.value != row['value']
                    or native['security_identity_receipt']['status'] != 'QUALIFIED_EXACT_SECURITY'):
                raise ValueError('shadow_native_valuation_binding')
        elif (row['metric'] != 'CURRENT_FY1_FPER' or row['state'] != 'QUALIFIED'
              or ref != 'kr-forward-valuation:' + vc['security_id'] + ':CURRENT_FY1_FPER'
              or fact['fields']['currency'] != 'KRW' or fact['decimal_value'] != row['value']
              or fact['input_receipt_sha256'] != row['input_receipt_sha256']):
            raise ValueError('shadow_kr_fper_owner_binding')
        if row.get('judgment_eligible') is False:
            # Validate the original snapshot first. A valid reference-only
            # observation is not a failed collection or global business veto.
            continue
        facts[ref] = dict(metric=row['metric'], ticker=ticker, security_id=vc['security_id'],
                          metadata=deepcopy(row),
                          source_fact=deepcopy(fact), registry=deepcopy(registry),
                          current_scope='FROZEN_INPUT_ONLY',
                          source_kind='ATOMIC_PROVIDER_SNAPSHOT' if native
                          else 'KIS_HOUSE_RESEARCH_NOT_CONSENSUS')
    if valuation_view is not None:
        from app.services.current_fresh_valuation import official_current_bindings
        from app.services.unavailable_price_valuation import parse_view
        view = parse_view(valuation_view)
        bindings = official_current_bindings(view)
        if bindings:
            # KR's calibration binds the whole forward wrapper; US binds the current view.
            bound = view
            if forward_view is not None:
                from app.services.kr_forward_valuation_context import KrForwardValuationView
                bound = KrForwardValuationView.model_validate(forward_view)
                if bound.native != view:
                    raise ValueError('shadow_official_current_forward_view_mismatch')
            if ((view.ticker, view.security_id, view.run_id) != (ticker, vc['security_id'], generation)
                    or digest(bound.model_dump(mode='json')) != vc['valuation_view_sha256']):
                raise ValueError('shadow_official_current_view_binding')
            if 'current_price' in context:
                quote = context['current_price'] or {}
                if (contract.number(quote.get('value')), quote.get('currency'), quote.get('as_of'), quote.get('basis')) != (
                        contract.number(view.price), view.currency, view.price_session.isoformat(), view.price_basis):
                    raise ValueError('shadow_official_current_quote_binding')
            for metric, binding in bindings.items():
                fact = binding['fact']
                proof = fact['official_current_multiple']
                ref = fact['fact_id']
                facts[ref] = dict(metric=metric, ticker=ticker, security_id=view.security_id,
                    metadata=dict(metric='OFFICIAL_CURRENT_' + metric, state='QUALIFIED',
                                  value=proof['value'], fact_ref=ref, overall_direction_use=False),
                    source_fact=fact, registry=binding['registry'], current_scope='FROZEN_INPUT_ONLY',
                    source_kind='OFFICIAL_CURRENT_MULTIPLE')
    # All qualified multiples reach the economic assessment. Their availability
    # proves the input, not cheapness; the model judges their business relevance.
    return facts


def tactical_catalog(context, ticker, security, *, source_generation_id=None):
    return assess_entry_candidates(context, ticker=ticker, security_id=security,
                                   source_generation_id=source_generation_id)


def absolute_discount(context):
    """Consume the frozen deterministic owner; never derive a range from multiples."""
    value = context['r2_valuation']
    if value.get('historical_context_only') is True:
        if value['compensating_discount']:
            raise ValueError('historical_reference_must_not_compensate_risk')
        return None
    if not (value['fundamental_valid'] and value['compensating_discount']):
        return None
    option, price = value['option'], context['current_price']
    refs = option['evidence_refs']
    permissions = _unique(context['source_use_projection']['source_permissions'], 'ref_id')
    candidates = context['r2_eligible_range_catalog']['fundamental_candidates']
    catalog = _unique(candidates, 'candidate_id')
    selected = option.get('source_candidate_ids') or []
    security_gate = value.get('security_gate', {})
    low, high, current = (contract.number(v) for v in
                          (option.get('low'), option.get('high'), price.get('value')))
    owned_refs = {ref for row in candidates for ref in row['evidence_refs']}
    if (option['status'] != 'RESOLVED' or option['ticker'] != context['ticker']
            or context.get('deterministic_fundamental_option') != option
            or security_gate.get('status') != 'PASS'
            or security_gate.get('basis_state') != 'RESOLVED'
            or security_gate.get('ticker') != context['ticker']
            or not selected or not set(selected) <= set(catalog)
            or any(catalog[cid].get('ticker') != context['ticker']
                   or catalog[cid].get('currency') != price.get('currency') for cid in selected)
            or not refs or not set(refs) <= owned_refs
            or not all('VALUATION' in permissions.get(ref, {}).get('allowed_uses', [])
                       for ref in refs)
            or not option.get('currency') or option['currency'] != price.get('currency')
            or None in (low, high, current) or not 0 < low <= high or current >= low):
        raise ValueError('shadow_absolute_range_owner_binding')
    return dict(kind='EXACT_OWNED_FUNDAMENTAL_DISCOUNT', evidence_refs=sorted(set(refs)),
                valuation_sha256=digest(value), option_id=option['option_id'])


def _filing_eps_observations(proof):
    """Keep a reported period and its same-role prior-year comparison, independent of TTM eligibility."""
    from datetime import date
    rows = [r for r in proof.get('observations', ())
            if r.get('metric') in ('basic_eps', 'diluted_eps') and r.get('occurrence_id')
            and r.get('period_start') and r.get('period_end') and r.get('publication_date')
            and ((r.get('context_id') and r.get('primary_sha256'))
                 or (r.get('subject_class') == 'ORDINARY' and r.get('xml_sha256')))]
    if proof.get('traded_share_class_unmatched'):
        return []
    def supported_dart(row):
        return (row.get('metric') in ('basic_eps', 'diluted_eps')
                and row.get('subject_class') == 'ORDINARY' and row.get('statement_basis') == 'CFS'
                and row.get('profit_scope') == 'TOTAL' and row.get('xml_unit_confirmed') is True
                and row.get('currency') == 'KRW' and row.get('unit') == 'KRW/shares' and row.get('unit_scale') == 1
                and row.get('period_start') and row.get('period_end') and row.get('xml_sha256')
                and row.get('publication_date') and row.get('occurrence_id'))
    def period_type(row):
        return row.get('period_type') or row.get('role')
    annual = []
    if 'annual_references' in proof:
        rows = [r for r in rows if supported_dart(r)]
        annual = [r for r in proof['annual_references'] if supported_dart(r)
                  and r.get('method') == 'CURRENT_VINTAGE_SUMMARY_REFERENCE'
                  and r.get('historical_public_vintage') is False and period_type(r) == 'ANNUAL']
        # Check same-method summary cells against each other and against any
        # comparable EPS note in this report. Neither can override a conflict.
        groups = {}
        def share_period(r):
            return r['accession'], r['metric'], r['period_start'], r['period_end']
        for r in rows + annual:
            groups.setdefault(share_period(r), set()).add(r['value'])
        rows = [r for r in rows if len(groups[share_period(r)]) == 1]
        annual = [r for r in annual if len(groups[share_period(r)]) == 1]
    current_rows = [r for r in rows if 'annual_references' not in proof or r.get('role') == 'current']
    send = []
    if current_rows:
        current = max(current_rows, key=lambda r:(r['period_end'],r['metric'] == 'diluted_eps',r['period_start']))
        if 'annual_references' in proof:
            # The latest eligible DART report can contain both a three-month
            # period and a cumulative period. Keep each same-method pair; do
            # not sum, annualize or grant denominator eligibility here.
            latest = [r for r in current_rows if r['accession'] == current['accession']
                      and r['period_end'] == current['period_end']]
            for kind in ('QUARTER', 'INTERIM_CUMULATIVE', 'ANNUAL'):
                group = [r for r in latest if period_type(r) == kind]
                if not group:
                    continue
                def prior_rows(r):
                    start, end = (date.fromisoformat(r[k]) for k in ('period_start','period_end'))
                    return [p for p in rows if p.get('role') == 'prior'
                            and p['metric'] == r['metric'] and p['accession'] == r['accession']
                            and period_type(p) == kind
                            and 350 <= (end - date.fromisoformat(p['period_end'])).days <= 380
                            and 350 <= (start - date.fromisoformat(p['period_start'])).days <= 380
                            and abs((end-start).days - (date.fromisoformat(p['period_end'])
                                     - date.fromisoformat(p['period_start'])).days) <= 2]
                # Prefer a complete same-method comparison over a standalone
                # diluted observation. Repeated equivalent source cells are
                # one observation; different eligible periods are ambiguous.
                group.sort(key=lambda r: (bool(prior_rows(r)), r['metric']=='diluted_eps',
                                           r['period_start'], r['occurrence_id']), reverse=True)
                chosen = group[0]
                if len({r['period_start'] for r in group}) != 1:
                    continue
                prior = prior_rows(chosen)
                send.append(chosen)
                if len({(r['period_start'],r['period_end']) for r in prior}) == 1:
                    send.append(min(prior,key=lambda r:r['occurrence_id']))
        else:
            end = date.fromisoformat(current['period_end'])
            comparable = [r for r in rows if r['metric'] == current['metric'] and r['accession'] == current['accession']
                          and period_type(r) == period_type(current)
                          and 350 <= (end - date.fromisoformat(r['period_end'])).days <= 380]
            send = [current, *sorted(comparable, key=lambda r:r['period_end'], reverse=True)[:1]]
            if proof.get('additional_primary_context'):
                # Distinguish quarter, current/prior cumulative and annual
                # originals; no arithmetic or denominator promotion here.
                annual_rows = [r for r in rows if r['role'] == 'ANNUAL' and r['period_end'] < current['period_end']]
                if annual_rows:
                    for role in ('QUARTER', 'INTERIM_CUMULATIVE'):
                        latest = [r for r in rows if r['role'] == role and r['period_end'] == current['period_end']
                                  and r['accession'] == current['accession']]
                        if latest:
                            first = max(latest,key=lambda r:r['metric']=='diluted_eps')
                            if first not in send:
                                send.append(first)
                            prior = [r for r in rows if r['metric'] == first['metric'] and r['role'] == role
                                     and r['accession'] == first['accession']
                                     and 350 <= (end - date.fromisoformat(r['period_end'])).days <= 380]
                            if len(prior) == 1 and prior[0] not in send:
                                send.append(prior[0])
                    send.append(max(annual_rows, key=lambda r:(r['period_end'],r['metric']=='diluted_eps')))
    if annual:
        prior = max(annual, key=lambda r:(r['period_end'], r['metric'] == 'diluted_eps'))
        send.append({**prior, 'current_vintage_annual_reference': True})
    result = []
    for row in send:
        item = {k: deepcopy(row[k]) for k in ('metric', 'value', 'period_start', 'period_end',
            'publication_date', 'accession', 'occurrence_id', 'context_id', 'unit', 'currency',
            'subject_class', 'dimensions', 'primary_sha256', 'xml_sha256', 'role', 'period_type',
            'precision_check', 'numerator_concept', 'numerator_note', 'distinct_entity_income_concepts',
            'current_vintage_annual_reference', 'profit_scope', 'statement_basis', 'table_line', 'line', 'column') if k in row}
        if row.get('reported_components'):
            item['reported_components'] = {name: {k: comp[k] for k in ('value','decimals') if k in comp}
                                           for name, comp in row['reported_components'].items()}
        result.append(item)
    return result


def official_price_diagnostics(view, subject, *, current_diagnostic_details=False):
    """Summarize the filing and own-history paths without sending the raw inventory to B2."""
    from app.services.historical_valuation_service import kr_archive_history_sample

    valuation = view.get('valuation_view') or {}
    quote = subject.get('current_price') or {}
    close = contract.number(quote.get('value'))
    same_quote = (close is not None and close > 0 and close == contract.number(valuation.get('price'))
                  and quote.get('currency') == valuation.get('currency')
                  and quote.get('as_of') == valuation.get('price_session')
                  and quote.get('basis') == valuation.get('price_basis'))
    inventory = valuation.get('denominator_candidate_inventory') or ()
    source = valuation.get('official_per_share') or {}
    feasibility = {row['method_family']: row for row in subject.get('method_feasibility', ())}
    history = valuation.get('retained_multiple_history') or {}
    retained = history.get('methods', {})
    methods = {
        'PER': ('HISTORICAL_TRAILING_PE_QUANTILE', {'basic_eps', 'diluted_eps'}),
        'PBR': ('HISTORICAL_PB_QUANTILE', {'common_equity', 'owners_parent_equity',
                                           'common_shares_outstanding'}),
    }
    result = {}
    for method, (family, components) in methods.items():
        proof = source.get(method) or {}
        occurrences = sum(row.get('metric') in components for row in inventory)
        reasons = list(proof.get('reasons') or ())
        own = retained.get(method) or {}
        history_observations = (own.get('statistics') or {}).get('deduplicated_observation_count') or 0
        history_status = own.get('status', 'MISSING')
        history_reasons = list(own.get('reasons') or ())
        if not own:
            # Existing catalog absence can confirm a gap. Its positive history belongs to
            # its own basis and cannot qualify a different filing denominator.
            history_reasons = [r for r in feasibility.get(family, {}).get('rejected_reasons', ())
                               if r.startswith('MISSING_HISTORICAL_')]
        value = contract.number(proof.get('value'))
        denominator_status = 'BASIS_UNRESOLVED' if occurrences else 'MISSING'
        if proof.get('qualified') and value is not None:
            denominator_status = 'QUALIFIED' if value > 0 else 'NONPOSITIVE'
        row = dict(denominator_occurrences=occurrences, denominator_status=denominator_status,
                   history_status=history_status, history_observations=history_observations,
                   reasons=sorted(set(reasons + history_reasons)))
        if current_diagnostic_details:
            # Preserve the current proof separately from the own-history gaps.
            # No historical exclusion is evidence of today's denominator cause.
            row.update(diagnostic_version='official-current-denominator-diagnostic-v1',
                current_reasons=sorted(set(reasons)),
                current_basis={key: deepcopy(proof[key]) for key in (
                    'method', 'currency', 'period_start', 'period_end', 'publication_date',
                    'profit_scope', 'statement_basis', 'subject_class', 'occurrence_ids',
                    'evidence_refs') if key in proof},
                diagnostic_sha256=digest(proof))
        sample = kr_archive_history_sample(own)
        if sample is None:
            others = history.get('archive_methods', {}).get(method, ())
            sample = max(others, key=lambda entry: (entry.get('valid_weeks') or 0, entry['method']), default=None)
        if sample:
            row['archive_history_sample'] = deepcopy(sample)
        if method == 'PER' and (observations := _filing_eps_observations(proof)):
            row['filing_observations'] = observations
        if method == 'PBR' and current_diagnostic_details and any(
                r.get('rounded_observation_only') for r in proof.get('observations', ())):
            row['book_observations'] = [
                {k: deepcopy(r[k]) for k in ('metric','value','unit','period_end','publication_date',
                    'accession','occurrence_id','primary_sha256','context_id','dimensions','zero_preferred_outstanding',
                    'reported_decimals','rounded_observation_only') if k in r}
                for r in proof['observations'] if r['metric'] in ('common_equity','common_shares_outstanding')]
            row['book_observation_scope'] = 'REPORTED_OPERANDS_ONLY_NO_BPS_OR_MULTIPLE_AUTHORITY'
        if proof.get('qualified') and value is not None:
            row['reported_per_share'] = {k: deepcopy(proof.get(k)) for k in
                ('method', 'value', 'currency', 'period_start', 'period_end', 'publication_date',
                 'occurrence_ids', 'evidence_refs', 'quote_basis_comparable')}
            comparable = same_quote and proof.get('quote_basis_comparable') is True
            row['reported_per_share']['quote_basis_comparable'] = comparable
            if comparable and proof.get('simple_multiple') is not None:
                row['reported_per_share']['simple_multiple'] = proof['simple_multiple']
                quote_evidence = proof.get('price_basis_evidence') or {}
                if 'numerator' in quote_evidence:
                    row['reported_per_share']['official_price_context'] = dict(
                        value=quote_evidence['numerator'], currency=proof['currency'], as_of=quote_evidence['quote_session'],
                        basis=quote_evidence['price_basis'], source_kind='KIS_UNADJUSTED_REGULAR_CLOSE')
        result[method] = row
    return result


def historical_price_context(context):
    """Project existing source-use qualified candidates, not a new price owner.

    A's tier is context. Keep distinct method/band IDs even when the old
    deterministic intersection is unresolved. Do not grant new source uses.
    """
    value = context['r2_valuation']
    if value.get('historical_context_only') is not True:
        return None
    if value['compensating_discount']:
        raise ValueError('historical_reference_must_not_compensate_risk')
    price = context.get('current_price') or {}
    current = contract.number(price.get('value'))
    if current is None or current <= 0:
        return None
    permissions = _unique(context['source_use_projection']['source_permissions'], 'ref_id')
    catalog = _unique(context['r2_eligible_range_catalog']['fundamental_candidates'], 'candidate_id')
    candidates = []
    for audit in value['method_audit']:
        candidate = audit['candidate']
        gate = audit['security_gate']
        if (gate.get('status') != 'PASS' or gate.get('basis_state') != 'RESOLVED'
                or gate.get('output_status') != 'RESOLVED' or gate.get('ticker') != context['ticker']
                or catalog.get(candidate['candidate_id']) != candidate
                or candidate.get('ticker') != context['ticker']
                or candidate.get('currency') not in ('USD','KRW')
                or candidate.get('currency') != price.get('currency')
                or candidate.get('contract') != 'm12co-fundamental-entry-candidate-builder-v1'
                or candidate.get('method_version') != 'v1'
                or candidate.get('quantile_band') not in ('P25_P50','P50_P75','P75_P90')
                or candidate.get('method_family') not in ('HISTORICAL_TRAILING_PE_QUANTILE',
                                                          'HISTORICAL_PB_QUANTILE')
                or candidate.get('entry_candidate_not_price_target') is not True
                or candidate.get('quality_state') != 'ARITHMETICALLY_SAFE_POLICY_SELECTION_REQUIRED'
                or candidate.get('disqualifying_reasons')):
            continue
        refs = candidate.get('evidence_refs') or []
        if not refs or not all('VALUATION' in (set(permissions.get(ref, {}).get('allowed_uses', ()))
                - set(permissions.get(ref, {}).get('prohibited_uses', ()))) for ref in refs):
            continue
        low, high = (contract.number(candidate.get(k)) for k in ('low','high'))
        if low is None or high is None or not 0 < low <= high:
            continue
        inputs = candidate.get('formula_inputs') or {}
        if inputs.get('denominator_ref') not in refs or inputs.get('history_ref') not in refs:
            continue
        # The existing candidate builder owns arithmetic; this is a projection
        # of its values and source IDs, not a newly generated range.
        row = {k: deepcopy(candidate[k]) for k in ('candidate_id','method_family','quantile_band',
                    'low','high','currency','formula_inputs','evidence_refs','assumptions')}
        row['relation_to_price'] = 'BELOW' if current < low else 'ABOVE' if current > high else 'INSIDE'
        if 'official_price_diagnostics' in context:
            row.update(origin='CANONICAL_HISTORICAL', quote_basis_comparable=True)
        row['a_selected_tier'] = audit['eligible_for_selected_tier']
        row['candidate_sha256'] = digest(candidate)
        candidates.append(row)
    if not candidates:
        return None
    option = value['option']
    return dict(scope='HISTORICAL_REFERENCE_NOT_FAIR_VALUE',
        ticker=context['ticker'], currency=price['currency'], current_price=deepcopy(price),
        candidates=candidates, method_conflict=value['method_conflict'],
        a_archetype=option['archetype'], a_regime_tier=option['valuation_regime_tier'])


def native_reference_for_b2(context, valuation_view, forward_view=None):
    """Use the same verified view as B, without copying its history into B."""
    if valuation_view is None:
        return None
    from app.services.unavailable_price_valuation import parse_view
    from app.services.provider_valuation_calibration_context import calibration_context
    view = parse_view(valuation_view)
    ref = deepcopy(view.provider_reference_context)
    if ref is None:
        return None
    if view.economic_qualification is not None:
        ref['economic_qualification'] = deepcopy(view.economic_qualification)
    if forward_view is not None:
        from app.services.kr_forward_valuation_context import KrForwardValuationView, calibration_context as kr_context
        forward = KrForwardValuationView.model_validate(forward_view)
        if forward.native != view:
            raise ValueError('native_reference_kr_view_mismatch')
        expected = kr_context(forward)
    else:
        expected = calibration_context(view)
    if expected != context['valuation_context'] or ref['ticker'] != context['ticker']:
        raise ValueError('native_reference_calibration_view_mismatch')
    quote = context.get('current_price') or {}
    price = contract.number(quote.get('value'))
    # A diagnostic quotient is not a recalculated or replacement native ratio.
    # Do not infer same-session comparability from close or identity alone.
    quote_matches = (price is not None and price>0 and price==contract.number(view.price)
        and quote.get('currency')==view.currency and quote.get('as_of')==view.price_session.isoformat()
        and quote.get('basis')==view.price_basis)
    ref['quote_basis_comparable'] = bool(quote_matches and (
        view.price_basis in ('close','regular_close') or view.unadjusted_price_binding is not None))
    if quote_matches:
        ref['reference_quote'] = dict(value=float(price),currency=view.currency,
            as_of=view.price_session.isoformat(),basis=view.price_basis,
            scope='DIAGNOSTIC_NOT_PROVIDER_SAME_SESSION_RECOMPUTATION')
        current_metrics = {m.metric: m for m in view.metrics if m.status=='QUALIFIED'}
        for row in ref['direct']:
            value = contract.number(row['value'])
            # Compare two independently available observations. Never
            # reconstruct a missing/denied atomic multiple as a diagnostic.
            if value is not None and value>0 and row['metric'] in current_metrics:
                quotient = float(price/value)
                if quotient != float('inf'):
                    row['reference_quote_quotient'] = round(quotient,4)
                    row['comparison_metric_ref'] = 'current-valuation:'+view.security_id+':'+row['metric']
    return ref


def append_native_reference_candidates(historical, reference, context):
    """Reuse C63's descriptive candidate catalog/selection, not its own-basis gate."""
    from scripts.m12co_entry_range_contract import provider_reference_candidates
    from scripts.m12cp_valuation_policy_contract import TIER_TO_BAND
    rows = provider_reference_candidates(reference)
    if not rows:
        return historical
    value = context['r2_valuation']
    if value.get('historical_context_only') is not True or value['compensating_discount']:
        raise ValueError('native_reference_requires_noncompensating_context')
    option = value['option']
    price = context.get('current_price')
    current = contract.number((price or {}).get('value'))
    tier = TIER_TO_BAND.get(option['valuation_regime_tier'])
    quote_comparable = reference.get('quote_basis_comparable') is True and current is not None and current>0
    denominator_basis = {d['ref_id']: d.get('own_denominator_basis_resolved') is True
                         for d in reference['direct']}
    candidates = []
    for candidate in rows:
        low,high = contract.number(candidate['low']),contract.number(candidate['high'])
        if low is None or high is None or not 0<low<=high:
            continue
        row = {k:deepcopy(candidate[k]) for k in ('candidate_id','method_family','quantile_band',
            'low','high','currency','formula_inputs','evidence_refs','assumptions',
            'origin','history_window','history_first','history_last','positive_periods','provider_formula_exact')}
        # An unadjusted local close does not establish the provider's per-share adjustment basis.
        comparable = quote_comparable and denominator_basis.get(candidate['formula_inputs']['denominator_ref'], False)
        row['relation_to_price'] = ('BELOW' if current<low else 'ABOVE' if current>high else 'INSIDE') if comparable else 'UNRESOLVED'
        row['quote_basis_comparable'] = bool(comparable)
        row['a_selected_tier'] = row['quantile_band']==tier
        row['candidate_sha256'] = digest(candidate)
        candidates.append(row)
    if not candidates:
        return historical
    if historical is None:
        historical = dict(scope='HISTORICAL_REFERENCE_NOT_FAIR_VALUE',ticker=context['ticker'],
            currency=reference['currency'],current_price=deepcopy(price),candidates=[],method_conflict=False,
            a_archetype=option['archetype'],a_regime_tier=option['valuation_regime_tier'])
    # Independent provider and own-weekly methods are never intersected or averaged.
    comparison_band = tier or 'P50_P75'
    selected = [r for r in candidates if r['quantile_band']==comparison_band]
    historical['provider_method_conflict'] = (len(selected)>1 and (
        max(contract.number(r['low']) for r in selected)>min(contract.number(r['high']) for r in selected)
        or len({r['relation_to_price'] for r in selected if r['relation_to_price']!='UNRESOLVED'})>1))
    historical['candidates'].extend(candidates)
    return historical


def technical_structure_context(context, selected, scenario):
    """Existing B evidence, with compact observations rather than ref IDs alone.

    Preserve the selected scenario separately. Do not grant new uses or import
    display-only price levels into the model's ENTRY catalog.
    """
    eligible = {r['ref_id'] for r in context['source_use_projection']['source_permissions']
                if 'ENTRY' in r.get('allowed_uses', ())}
    support_refs = set(selected.get('evidence_refs', ())) if selected else {
        ref for row in context.get('r2_eligible_range_catalog', {}).get('tactical_candidates', ())
        for ref in row.get('evidence_refs', ())}
    fields = {
        'chart_timeframe': ('timeframe','candle','volume_ratio_20','price_basis','quality','range_position_pct'),
        'chart_support_zone': ('zone_low','zone_high','currency','timeframe','entry_role','entry_role_basis','confirmation_bar'),
        'chart_resistance_zone': ('zone_low','zone_high','currency','timeframe','entry_role','entry_role_basis'),
        'chart_structure_atr': ('value','currency','timeframe','period'),
        'chart_fibonacci': ('anchor_type','low_price','high_price','low_date','high_date','retracements','timeframe','confidence','currency'),
        'chart_major_swing': ('kind','price','currency','timeframe','confirmed_at'),
        'chart_box': ('box_low','box_high','currency','timeframe','width_pct'),
        'chart_state': ('state','reasons','user_semantics','blocking_unknowns'),
    }
    result = []
    for row in context['decision_evidence']:
        ref, label = row['ref_id'], row.get('label')
        if ref not in eligible or label not in fields:
            continue
        if scenario and ref == scenario['evidence_ref']:
            continue
        if label == 'chart_support_zone' and ref not in support_refs:
            continue
        observation = _statement(row)
        if not observation:
            continue
        value = {k: deepcopy(observation[k]) for k in fields[label] if k in observation}
        if value:
            result.append(dict(ref_id=ref, label=label, as_of=row.get('as_of'), observation=value,
                scope='GENERAL_CHART_CONTEXT_NOT_SELECTED_SCENARIO' if label == 'chart_state' else 'EXISTING_ENTRY_CONTEXT'))
    return result


def build_request(*, settings, context, accepted, core, pass_a, source_generation_id,
                  valuation_view=None, forward_view=None, technical_flow_context=None, valuation_method_bundle=None):
    if not settings.newbuyer_qualified_valuation_shadow:
        return None
    before = digest([context, accepted, core, pass_a])
    ticker = context['ticker']
    if (context['source_evidence_binding']['ticker'] != ticker
            or context['source_evidence_binding']['source_generation_id'] != source_generation_id
            or context['frozen_pass_a_classification'] != pass_a):
        raise ValueError('shadow_frozen_subject_identity')
    facts = qualified_facts(context, ticker, source_generation_id, valuation_view=valuation_view,
                            forward_view=forward_view)
    capability = deepcopy(context['r2_policy_capability'])
    if (core['effects'] != context['r2_core_effects']
            or core['binding_sha256'] != digest(dict(atomic=core['atomic_claims'],
                                                     effects=core['effects']))
            or capability['core_binding_sha256'] != core['binding_sha256']
            or capability['ticker'] != ticker
            or capability['source_binding_sha256']
            != context['source_evidence_binding']['source_use_binding_sha256']
            or capability['source_binding_sha256'] != context['source_use_projection']['binding_sha256']
            or context['source_evidence_binding']['emitted_evidence_sha256']
            != canonical_source_metadata_sha256(context['decision_evidence'])):
        raise ValueError('shadow_frozen_core_binding')
    for key in ('positive', 'negative', 'confidence', 'quality', 'holder_risk'):
        values = capability[key]
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise ValueError('shadow_business_capability_shape')
        if (len(values) != len(set(values)) or set(values) & set(facts)
                or not set(values) <= set(core['effects'])):
            raise ValueError('shadow_business_capability_scope')
    subject = dict(ticker=ticker, security_id=context['valuation_context']['security_id'],
                   source_generation_id=source_generation_id,
                   capability=capability, frozen_overall=accepted['overall_direction'],
                   facts=facts, absolute_discount=absolute_discount(context),
                   current_price=deepcopy(context['current_price']),
                   tactical_catalog=tactical_catalog(context, ticker,
                        context['valuation_context']['security_id'],
                        source_generation_id=source_generation_id),
                   selected_tactical_candidate=accepted['tactical_choice'],
                   frozen_business_claims=deepcopy(core['atomic_claims']),
                   frozen_classification=deepcopy(pass_a),
                   frozen_holder={k: deepcopy(v) for k, v in accepted.items()
                                  if k.startswith('holder')},
                   frozen_authority=dict(core=digest(core), capability=digest(capability),
                       pass_a=digest(pass_a), accepted_b=digest(accepted),
                       context=digest(context)))
    if valuation_view is not None:
        from app.services.unavailable_price_valuation import parse_view
        qualification = parse_view(valuation_view).economic_qualification
        if qualification is not None:
            subject['provider_valuation_economic_qualification'] = deepcopy(qualification)
    if 'native_technical_context' in context:
        subject['native_technical_context'] = deepcopy(context['native_technical_context'])
    if valuation_method_bundle is not None:
        from app.services.valuation_method_owner import bind_request_context, verify_bundle
        valuation_method_bundle = bind_request_context(valuation_method_bundle, context, valuation_view)
        verify_bundle(valuation_method_bundle, authority=subject['frozen_authority'])
        subject['valuation_method_owner'] = deepcopy(valuation_method_bundle)
    if technical_flow_context is not None:
        if (technical_flow_context['ticker'] != ticker
                or technical_flow_context['security_id'] != subject['security_id']
                or technical_flow_context['source_generation'] != source_generation_id):
            raise ValueError('b2_stock_flow_subject_scope')
        subject['technical_flow_context'] = deepcopy(technical_flow_context)
    selected = next((c for c in subject['tactical_catalog']
                     if c['candidate_id'] == subject['selected_tactical_candidate']), None)
    scenario = selected_entry_scenario(context, selected)
    if scenario is not None:
        subject['selected_entry_scenario'] = scenario
    from app.services.entry_execution_context import bind_subject
    subject['entry_execution_context'] = bind_subject(subject, context)
    if subject.get('native_technical_context', {}).get('comparison_version') == 1:
        subject['technical_structure_context'] = technical_structure_context(context, selected, scenario)
        from app.services.entry_structure_comparison import build_context as compare_structures
        subject['entry_structure_comparison'] = compare_structures(context, subject)
    if 'economic_context' in context:
        subject['economic_context'] = deepcopy(context['economic_context'])
        economic = subject['economic_context']
        if 'business_assessment' in economic:
            from scripts.m12ds_r4_r4_policy import visible_business_assessment
            visible = {r['ref_id'] for r in economic['observations']}
            scoped = visible_business_assessment(core['business_assessment'], visible)
            if scoped != economic['business_assessment']:
                raise ValueError('shadow_frozen_business_assessment')
            if 'business_reason_refs' in accepted:
                allowed = {ref for rows in scoped.values() for row in rows for ref in row['evidence_refs']}
                selected = accepted['business_reason_refs']
                if set(selected) != {'overall', 'holder'} or any(not set(refs) <= allowed for refs in selected.values()):
                    raise ValueError('shadow_frozen_business_reason_refs')
                economic['business_reason_refs'] = deepcopy(selected)
        subject['economic_context']['overall_reason_class'] = accepted.get('overall_reason_class')
        from app.services.integrated_valuation_policy import history_enabled, CURRENT_ONLY
        use_history = history_enabled(context)
        historical = historical_price_context(context) if use_history else None
        if not use_history:
            subject['valuation_history_policy'] = CURRENT_ONLY
        if 'official_price_diagnostics' in context:
            subject['official_price_diagnostics'] = deepcopy(context['official_price_diagnostics'])
        reference = native_reference_for_b2(context, valuation_view, forward_view)
        if reference is not None:
            subject['provider_reference_context'] = reference
            if use_history:
                historical = append_native_reference_candidates(historical,reference,context)
        if 'official_price_diagnostics' in context and use_history:
            from app.services.historical_valuation_service import append_official_history_candidates
            historical = append_official_history_candidates(historical, valuation_view, context)
        if historical is not None:
            subject['historical_price_context'] = historical
    request = dict(contract=contract.CONTRACT, prompt=contract.PROMPT, subject=subject,
                   output_schema=contract.output_schema(subject), shadow_only=True,
                   dispatch_authorized=False, persistence_authorized=False,
                   delivery_authorized=False)
    wire, receipt = project_provider_wire_schema(
        contract.obj(dict(new_buyer_shadow=request['output_schema'])))
    scan = scan_provider_structured_output_schema(wire)
    if scan['status'] != 'PASS':
        raise ValueError('shadow_provider_wire_schema_gap')
    request.update(provider_wire_schema=wire, provider_wire_receipt=receipt,
                   provider_dialect_validation=scan)
    request['request_sha256'] = digest(request)
    if digest([context, accepted, core, pass_a]) != before:
        raise ValueError('shadow_authority_mutation')
    return request


def validate_result(output, request):
    if request['request_sha256'] != digest({k: v for k, v in request.items()
                                            if k != 'request_sha256'}):
        raise ValueError('shadow_request_drift')
    if request['output_schema'] != contract.output_schema(request['subject']):
        raise ValueError('shadow_schema_drift')
    return contract.validate_output(output, request['subject'])


def validate_wire_result(output, request):
    """Wire removes uniqueItems only; exact-ref uniqueness remains a local gate."""
    errors = contract.validate_json_schema(output, request['provider_wire_schema'])
    if errors:
        return dict(status='FAIL', errors=['SHADOW_WIRE_SHAPE'] + errors)
    return validate_result(output['new_buyer_shadow'], request)
