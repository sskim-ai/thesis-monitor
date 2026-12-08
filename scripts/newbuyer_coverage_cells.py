"""Category applicability from current typed metric contracts and branches.

Code identity does not establish a financial fact or prove review. A category
can be inapplicable only within its validated metric's actual calculation path.
"""
from scripts.newbuyer_fper_prerequisite_scope import CATEGORIES

CONTRACT = "newbuyer-security-basis-applicability-coverage-v1"
NATIVE = "app/services/provider_native_valuation_snapshot.py"
FRESH = "app/services/current_fresh_valuation.py"
KIS = "scripts/kis_current_fy1_owner.py"
BUSINESS = "app/services/canonical_business_quality_owner.py"


def requirements(metric, family, security=None):
    """Category requirements for a metric family, checked by each cell builder."""
    result = []
    for category in CATEGORIES:
        required, reason, path = True, 'Existing producer consumes or gates this semantic domain.', NATIVE
        if family == 'ATOMIC':
            if category in {'PRICE_TO_SECURITY_BINDING', 'VALUATION_CURRENCY_BASIS',
                            'SHARE_OR_DENOMINATOR_BASIS', 'BUSINESS_SOURCE_QUALITY'}:
                required = False
                reason = {
                    'PRICE_TO_SECURITY_BINDING': 'Current price is CONTEXT_ONLY; no price/native-ratio arithmetic.',
                    'VALUATION_CURRENCY_BASIS': 'No reporting-currency/price-currency conversion; provider identity currency checks stay in exact identity scope. Null currency is not currency clearance.',
                    'SHARE_OR_DENOMINATOR_BASIS': 'Atomic provider field is consumed without EPS/share reconstruction or share-unit adjustment.',
                    'BUSINESS_SOURCE_QUALITY': 'Reported-business quality is a separate BUSINESS_GLOBAL decision input, not an atomic valuation denominator.',
                }[category]
                path = FRESH if category == 'PRICE_TO_SECURITY_BINDING' else NATIVE
            if category == 'DEPOSITARY_OR_ADR_CONVERSION' and security:
                kind = str(security.get('security_type', '')).lower()
                if kind == 'common_stock' and security.get('issuer_type') != 'adr':
                    required = False
                    reason = ('Hash-bound security input selects the direct common-stock producer path; '
                              'no depositary conversion arithmetic or cross-security transfer is consumed. '
                              'This does not clear a failed exact-provider-identity gate.')
        elif family == 'DERIVED_KIS':
            path = KIS
            if category == 'BUSINESS_SOURCE_QUALITY':
                required, reason = False, 'Uses KIS research EPS, not reported business-quality fields.'
            if category == 'DEPOSITARY_OR_ADR_CONVERSION':
                required, reason = False, 'Domestic KIS product/standard-code equality and KRW/KRW-per-share quotient; no cross-security conversion exists in this path.'
        else:
            raise ValueError('unsupported_metric_family')
        result.append(dict(category=category, metric=metric, required=required,
            requirement_owner_contract=CONTRACT, requirement_proof_kind='TYPED_METRIC_CONTRACT',
            requirement_reason=reason, requirement_contract_refs=[path],
            necessity_derived_from_legacy=False))
    return result


def base_cell(req, ticker, ref, generation, security, owner):
    from app.services.unified_snapshot_contract import digest
    return dict(**req, ticker=ticker, metric_ref=ref, required_for_metric_refs=[ref] if req['required'] else [],
        category_requirement_basis=req['requirement_reason'], coverage_disposition='UNRESOLVED',
        coverage_proof_kind='COMPOSED_TYPED_OWNER', owner_state='UNKNOWN', scope_level='METRIC_SCOPED',
        owner_contract=owner.get('contract'), owner_ref=owner.get('receipt_sha256', owner.get('snapshot_sha256')),
        owner_decision_version=None, owner_field_eligibility={}, owner_as_of=None, owner_effective_at=None,
        owner_temporal_scope=None, source_generation=generation, security_id=security,
        applies_to_metric_refs=[ref] if req['required'] else [], not_applicable_to_metric_refs=[],
        not_applicable_reason_codes=[], denial_reason_codes=[], qualification_reason_codes=[],
        input_refs=[], input_sha256=digest(owner), missing_fields=[])


def nonapplicable(cell, *, branch, input_refs):
    """Describe a checked input branch; never grant a current qualified state."""
    if cell['required'] or not branch or not input_refs or not cell['owner_ref']:
        raise ValueError('required_or_unproved_domain_cannot_be_not_applicable')
    # Preserve the consumer's non-authoritative semantic-proof class: it cannot
    # become QUALIFIED/DENIED. Its basis is this typed branch, not reviewed files.
    cell.update(coverage_disposition='PROVEN_NOT_APPLICABLE', coverage_proof_kind='PRODUCER_SEMANTICS',
        owner_state=None, owner_decision_version='CURRENT_TYPED_METRIC_BRANCH_V1',
        owner_field_eligibility={'semantic_domain_consumed': False, 'metric_branch': branch},
        owner_temporal_scope='CURRENT_INPUT_BRANCH_ONLY: not a current security or financial verdict',
        not_applicable_to_metric_refs=[cell['metric_ref']],
        not_applicable_reason_codes=['VALIDATED_METRIC_BRANCH_DOES_NOT_USE_DOMAIN'],
        input_refs=input_refs)
    return cell


def finish(cell):
    if cell['coverage_disposition'] == 'PROVEN_NOT_APPLICABLE':
        if (cell['required'] or cell['coverage_proof_kind'] != 'PRODUCER_SEMANTICS'
                or cell['owner_state'] is not None or not cell['input_refs']):
            raise ValueError('invalid_not_applicable_proof')
        return cell
    if cell['coverage_proof_kind'] == 'PRODUCER_SEMANTICS':
        cell['missing_fields'].append('runtime_or_composed_current_decision_owner')
    needed = ['owner_contract', 'owner_ref', 'owner_decision_version', 'owner_field_eligibility',
              'owner_as_of', 'owner_temporal_scope', 'source_generation', 'security_id', 'input_refs']
    cell['missing_fields'] = sorted(set(cell['missing_fields'] + [k for k in needed if not cell.get(k)]))
    if cell['missing_fields'] or cell['owner_state'] == 'UNKNOWN':
        cell['coverage_disposition'], cell['owner_state'] = 'UNRESOLVED', 'UNKNOWN'
    else:
        cell['coverage_disposition'] = 'PROVEN_APPLICABLE'
    return cell


def native_cell(req, ticker, ref, source, snapshot, security, *, validated_metric):
    from app.services.unified_snapshot_contract import digest
    view = source['valuation_view']
    # _source_context validates CurrentMultiple once, including atomic value
    # equality, context-only price, no denominator and exact input references.
    if (validated_metric.metric != req['metric'] or validated_metric.native_snapshot is None
            or validated_metric.native_snapshot.model_dump(mode='json') != snapshot
            or view['ticker'] != ticker or security.get('ticker') != ticker
            or view['security_id'] != security.get('canonical_security_id')
            or view['security_sha256'] != digest(security)
            or view['run_id'] != source['fresh_run_id']
            or req not in requirements(req['metric'], 'ATOMIC', security)):
        raise ValueError('native_coverage_typed_metric_binding')
    cell = base_cell(req, ticker, ref, view['run_id'], view['security_id'], snapshot)
    if not req['required']:
        return nonapplicable(cell, branch='ATOMIC_PROVIDER_SNAPSHOT_CONTEXT_ONLY',
            input_refs=[snapshot['snapshot_sha256'], digest(validated_metric.model_dump(mode='json')),
                snapshot['security_identity_receipt']['receipt_sha256'], view['security_sha256']])
    identity = snapshot['security_identity_receipt']
    exact = identity['status'] == 'QUALIFIED_EXACT_SECURITY'
    cell.update(owner_decision_version=snapshot['contract']+' + '+identity['contract'],
        owner_field_eligibility={'new_buyer_valuation_context_eligible': snapshot['new_buyer_valuation_context_eligible'],
                                 'identity_admitted': exact},
        owner_as_of=snapshot['retrieval_timestamp'], owner_effective_at=snapshot['metric_asof'],
        owner_temporal_scope='PROVIDER_LATEST_SNAPSHOT_AT_RETRIEVAL; underlying metric-as-of remains unknown when null',
        input_refs=[snapshot['snapshot_sha256'], snapshot['source_receipt_sha256'],
                    identity['receipt_sha256'], view['security_sha256']])
    category = req['category']
    if category in {'SECURITY_IDENTITY', 'PROVIDER_SECURITY_BINDING', 'VALUATION_SECURITY_BASIS'}:
        cell['owner_state'] = 'QUALIFIED' if exact else 'DENIED'
        cell['qualification_reason_codes'] = ['EXACT_PROVIDER_SECURITY_ADMISSION'] if exact else []
        cell['denial_reason_codes'] = identity['reasons'] if not exact else []
    elif category == 'SECURITY_CLASS_OR_LISTING':
        from app.services.provider_native_valuation_snapshot import MARKETS, _exchange
        if snapshot['provider'] == 'kiwoom':
            listing_pass = any(identity['market_exchange'] in aliases
                and security['exchange'] in {'KRX', aliases[0]} for aliases in MARKETS.values())
        else:
            listing_pass = (identity['market_exchange'] in {'NASDAQ', 'NYSE'}
                            and identity['market_exchange'] == _exchange(security['exchange']))
        cell['owner_state'] = 'QUALIFIED' if listing_pass else 'DENIED'
        cell['owner_field_eligibility']['listing_predicate'] = listing_pass
        cell['owner_field_eligibility']['requested_listing'] = security['exchange']
        cell['owner_field_eligibility']['returned_listing'] = identity['market_exchange']
        cell['qualification_reason_codes'] = ['BOUND_LISTING_PREDICATE_NOT_WHOLE_SHARE_CLASS_CLEARANCE'] if listing_pass else []
        cell['denial_reason_codes'] = [] if listing_pass else ['BOUND_PROVIDER_LISTING_PREDICATE_FAILED']
    elif category == 'DEPOSITARY_OR_ADR_CONVERSION':
        adr_denied = 'UNAVAILABLE_ADR_CONVERSION' in identity['reasons']
        if exact:
            cell['owner_state'] = 'QUALIFIED'
            cell['qualification_reason_codes'] = ['DIRECT_SECURITY_ADMISSION_GUARD_PASSED_NO_CONVERSION_GRANTED']
        elif adr_denied:
            cell['owner_state'], cell['denial_reason_codes'] = 'DENIED', ['UNAVAILABLE_ADR_CONVERSION']
        else:
            cell['missing_fields'] = ['depositary_specific_eligibility_decision']
    elif category == 'VALUATION_HORIZON_OR_PERIOD':
        # Qualified here means the declared label/snapshot temporal scope is
        # owned, not that a missing ratio or an exact metric date is available.
        cell['owner_state'] = 'QUALIFIED'
        cell['qualification_reason_codes'] = ['DECLARED_PROVIDER_METRIC_SEMANTICS_ONLY']
        cell['owner_field_eligibility']['semantic_scope'] = snapshot['metric_semantic']
        if req['metric'] == 'FORWARD_PE':
            cell['owner_field_eligibility']['horizon_authority'] = snapshot['horizon_authority']
            cell['owner_field_eligibility']['provider_horizon'] = snapshot['provider_horizon']
            cell['owner_field_eligibility']['canonical_horizon'] = snapshot['canonical_horizon']
    elif category == 'VALUATION_SOURCE_QUALITY':
        cell['owner_state'] = 'QUALIFIED' if snapshot['new_buyer_valuation_context_eligible'] else 'DENIED'
        cell['qualification_reason_codes'] = [snapshot['state']] if cell['owner_state'] == 'QUALIFIED' else []
        cell['denial_reason_codes'] = [snapshot['state']] if cell['owner_state'] == 'DENIED' else []
        qualification = next((r for r in (view.get('economic_qualification') or {}).get('decisions', ())
                              if r['metric'] == snapshot['metric']), None)
        if qualification is not None:
            if qualification['native_snapshot_sha256'] != snapshot['snapshot_sha256']:
                raise ValueError('native_coverage_economic_snapshot_binding')
            cell['owner_field_eligibility'].update(economic_judgment_eligible=qualification['judgment_eligible'],
                new_buyer_valuation_context_eligible=qualification['judgment_eligible'],
                provider_snapshot_new_buyer_valuation_context_eligible=snapshot['new_buyer_valuation_context_eligible'])
            cell['input_refs'].append(qualification['decision_sha256'])
            if not qualification['judgment_eligible'] and snapshot['display_eligible']:
                cell.update(owner_state='DENIED', qualification_reason_codes=[],
                    denial_reason_codes=qualification['reason_codes'],
                    owner_contract=qualification['contract'], owner_ref=qualification['decision_sha256'],
                    owner_decision_version=qualification['contract'])
    else:
        raise AssertionError(category)
    return finish(cell)


def official_cells(ticker, ref, item):
    """Apply existing category coverage to a filing-backed multiple from the numeric adapter."""
    from app.services.unified_snapshot_contract import digest
    fact = item['source_fact']
    proof = fact['official_current_multiple']
    proof_hash = digest(proof)
    inputs = [proof_hash, proof['security_basis_sha256'], proof['price_context_sha256'],
              *proof['occurrence_ids'], *proof['evidence_refs'], *proof['price_basis_receipts'].values()]
    unused = {'BUSINESS_SOURCE_QUALITY': 'The separate business-quality owner retains its global role.',
              'PROVIDER_SECURITY_BINDING': 'No atomic provider multiple participates in this official calculation.',
              'DEPOSITARY_OR_ADR_CONVERSION': 'Common traded share and filing denominators are matched directly.'}
    for category in CATEGORIES:
        req = dict(category=category, metric=item['metadata']['metric'], required=category not in unused,
            requirement_owner_contract=CONTRACT, requirement_proof_kind='TYPED_METRIC_CONTRACT',
            requirement_reason=unused.get(category, 'Completed close and filing denominator on the same share basis.'),
            requirement_contract_refs=[FRESH], necessity_derived_from_legacy=False)
        owner = dict(contract=fact['source_method'], receipt_sha256=proof_hash)
        cell = base_cell(req, ticker, ref, proof['run_id'], proof['security_id'], owner)
        if not req['required']:
            yield nonapplicable(cell, branch='DIRECT_OFFICIAL_COMMON_SHARE_MULTIPLE', input_refs=inputs)
            continue
        cell.update(owner_state='QUALIFIED', owner_decision_version=proof['filing_method'],
            owner_field_eligibility=dict(metric=proof['metric'], share_basis=proof['share_basis'],
                currency=proof['currency'], denominator_unit=proof['denominator_unit'],
                price_basis=proof['price_basis'], price_comparison_basis=proof['price_comparison_basis']),
            owner_as_of=proof['source_cutoff'], owner_effective_at=proof['price_session'],
            owner_temporal_scope=dict(price_session=proof['price_session'],
                publication_date=proof['publication_date'], period_start=proof['denominator_period_start'],
                period_end=proof['denominator_period_end']),
            input_refs=inputs, qualification_reason_codes=['EXACT_FILING_CURRENT_MULTIPLE'])
        yield finish(cell)


def acquisition_denial_cell(req, ticker, ref, source, metric):
    """A sealed provider capture failure denies only that provider's ratio."""
    from datetime import datetime
    from app.services.unified_snapshot_contract import digest
    view = source['valuation_view']
    denial = source.get('provider_valuation_denial') or {}
    if (denial.get('contract') != 'provider-native-valuation-unavailable-v1'
            or denial['run_id'] != view['run_id'] or denial['security_sha256'] != view['security_sha256']
            or view['ticker'] != ticker or req['metric'] != metric['metric']
            or metric['value'] is not None or metric['native_snapshot'] is not None
            or metric['status'] != 'UNAVAILABLE' or metric['source_method'] != 'sealed_native_valuation_acquisition_denial'
            or list(metric['input_hashes']) != [denial['acquisition_binding']]
            or denial['reason'] != metric['denial_reason'] or denial['reason'] not in
                {'UNAVAILABLE_PROVIDER_REQUEST_NOT_COMPLETED', 'UNAVAILABLE_PROVIDER_RESPONSE'}):
        raise ValueError('sealed_provider_acquisition_denial_binding')
    started, cutoff = (datetime.fromisoformat(denial[key]) for key in ('started_at', 'cutoff'))
    if started.utcoffset() is None or cutoff.utcoffset() is None or not started <= cutoff:
        raise ValueError('sealed_provider_acquisition_denial_window')
    required = req['category'] == 'VALUATION_SOURCE_QUALITY'
    req = dict(req, required=required, requirement_reason=(
        'The sealed acquisition records no usable provider response.' if required else
        'No provider observation reached this semantic domain.'))
    cell = base_cell(req, ticker, ref, view['run_id'], view['security_id'],
                     dict(denial, receipt_sha256=denial['acquisition_binding']))
    refs = [denial['acquisition_binding'], digest(denial), view['security_sha256']]
    if not required:
        return nonapplicable(cell, branch='NO_PROVIDER_RESPONSE_TO_EVALUATE', input_refs=refs)
    cell.update(owner_state='DENIED', owner_decision_version=denial['contract'],
        owner_field_eligibility=dict(metric=metric['metric'], captured_usable_response=False),
        owner_as_of=denial['cutoff'], owner_temporal_scope=dict(started_at=denial['started_at'], cutoff=denial['cutoff']),
        input_refs=refs, denial_reason_codes=[denial['reason']])
    return finish(cell)


def kis_cell(req, ticker, ref, source, row, view_hash):
    # KrForwardValuationView in _source_context has already replayed current_fper
    # and checked EPS identity, units, dates and the price/security binding.
    view, fper = source['valuation_view'], row['current_fper']
    if (view['ticker'] != ticker or row['security_code'] != ticker or view['currency'] != 'KRW'
            or not ticker.isascii() or not ticker.isdigit() or len(ticker) != 6
            or req not in requirements('CURRENT_FY1_FPER', 'DERIVED_KIS')
            or row['price'] is not None and row['price']['canonical_security_id'] != view['security_id']):
        raise ValueError('kis_coverage_typed_metric_binding')
    cell = base_cell(req, ticker, ref, view['run_id'], view['security_id'], fper)
    if not req['required']:
        return nonapplicable(cell, branch='KIS_FY1_PRICE_EPS:'+fper['state'],
            input_refs=[fper['receipt_sha256'], view_hash, view['security_sha256']])
    eps, price, action = row['eps'], row['price'], row['action']
    if fper['state'] != 'QUALIFIED':
        cell['missing_fields'] = ['field_specific_current_decision', 'decision_version',
            'field_eligibility', 'field_effective_time', 'typed_denial_source_receipt_binding']
        cell['input_refs'] = [fper['receipt_sha256'], view_hash]
        cell['limitation'] = ('UNAVAILABLE_EPS preserves nonavailability but is returned before EPS security/date, '
            'current price and action scope are assessed. Acquisition time and wrapper generation do not '
            'supply those field decisions. Required derived domains remain unresolved, not DENIED or N/A.')
        return finish(cell)
    cell.update(owner_state='QUALIFIED', owner_decision_version=eps['contract']+' + '+action['contract'],
        owner_field_eligibility={'allowed_roles': fper['allowed_roles'], 'state': fper['state'],
            'eps_unit': eps['unit'], 'price_currency': price['currency'],
            'scope': 'EXACT_CURRENT_CLOSE_AND_DATED_HOUSE_RESEARCH_EPS_ONLY'},
        owner_as_of=eps['query_time'], owner_effective_at=fper['session_date'],
        owner_temporal_scope={'eps_estimate_date': eps['estdate'], 'fy1_period': eps['period'],
            'price_session': price['session_date'], 'price_retrieved_at': price['retrieved_at'],
            'action_window': action['guard_envelope'], 'not_current_estimate': True},
        input_refs=[fper['receipt_sha256'], eps['receipt_sha256'], price['receipt_sha256'],
                    action['receipt_sha256'], view_hash],
        qualification_reason_codes=['EXACT_REPLAYED_KIS_PRICE_EPS_ACTION_COMPOSITION'])
    return finish(cell)


def business_cell(ticker, source):
    view, quality = source['valuation_view'], source['quality_view']
    fact, receipt = quality['fact'], quality['receipt']
    req = dict(category='BUSINESS_SOURCE_QUALITY', metric='SELECTED_REPORTED_BUSINESS', required=True,
        requirement_owner_contract=CONTRACT, requirement_proof_kind='TYPED_METRIC_CONTRACT',
        requirement_reason='Independent selected reported-business gate; never a valuation metric denominator.',
        requirement_contract_refs=[BUSINESS], necessity_derived_from_legacy=False)
    from app.services.reported_financial_limitation import bound_quality
    stale = bound_quality(source['projection'], quality) if fact is None else None
    if stale is not None:
        if fact is not None or stale['ticker'] != ticker or source['financial_state']['status'] != 'STALE_REPORTED_FINANCIAL_LIMITATION':
            raise ValueError('stale_business_coverage_scope')
        ref = 'unavailable-business:' + ticker + ':' + receipt['receipt_sha256']
        cell = base_cell(req, ticker, ref, view['run_id'], view['security_id'], receipt)
        cell.update(scope_level='BUSINESS_GLOBAL', owner_state='DENIED',
            owner_decision_version=stale['contract'],
            owner_field_eligibility={'directional_use_allowed': False, 'valuation_denominator_allowed': False,
                                     'security_valuation_transfer': False},
            owner_as_of=stale['cutoff'], owner_effective_at=stale['market_date'],
            owner_temporal_scope={'source_period': stale['selected_period'], 'filing_date': stale['filing_date'],
                                  'age_days': stale['age_days'], 'cadence_days': stale['cadence_days']},
            input_refs=[receipt['receipt_sha256'], receipt['projection_sha256'], stale['receipt_sha256']],
            denial_reason_codes=[stale['reason']])
        return finish(cell)
    cell = base_cell(req, ticker, receipt['canonical_ref'], view['run_id'], view['security_id'], receipt)
    fields = [field for out in receipt['owner_outputs'] for field in out['quality']['fields'].values()]
    cell.update(scope_level='BUSINESS_GLOBAL', owner_state='DENIED' if any(r['state'] == 'denied' for r in fields) else 'QUALIFIED',
        owner_decision_version=fact['fields']['decision_version'],
        owner_field_eligibility={'fields': fields, 'security_valuation_transfer': False},
        owner_as_of=fact['as_of_date'], owner_effective_at=fact['as_of_date'],
        owner_temporal_scope={'source_period': fact['as_of_date'],
            'filing_dates': sorted({o['metadata']['filing_date'] for o in receipt['owner_outputs']})},
        input_refs=[receipt['receipt_sha256'], receipt['projection_sha256'], receipt['fact_sha256']],
        qualification_reason_codes=[] if any(r['state'] == 'denied' for r in fields) else ['SELECTED_FIELDS_USABLE'],
        denial_reason_codes=fact['fields']['reason_codes'] if any(r['state'] == 'denied' for r in fields) else [])
    if any(r['state'] not in {'denied', 'verified_usable', 'caution_usable'} for r in fields):
        cell['owner_state'] = 'UNKNOWN'
    return finish(cell)


def price_prerequisite_cell(req, ticker, ref, source, metric, *, validated_view):
    """The V2 early-return path consumes price state, not missing denominators.

    The typed price denial and exact metric branch establish applicability.
    They do not grant any current security, currency, or denominator decision.
    """
    from app.services.completed_price_state import require_runtime
    from app.services.unified_snapshot_contract import digest
    view = validated_view
    state = require_runtime(view.price_state)
    if (view.ticker != ticker or req['category'] not in CATEGORIES or req['metric'] != metric['metric']
            or metric not in [m.model_dump(mode='json') for m in view.metrics]
            or state.state == 'AVAILABLE' or metric['price_state_ref'] != state.receipt_sha256
            or metric['native_snapshot'] is not None or metric['status'] != 'UNAVAILABLE'
            or metric['source_method'] != 'price_prerequisite_short_circuit'
            or metric['price_dependency'] != 'CURRENT_PRICE_ARITHMETIC_REQUIRED'
            or metric['value'] is not None or metric['denominator'] is not None):
        raise ValueError('price_prerequisite_coverage_scope')
    required = req['category'] in {'PRICE_TO_SECURITY_BINDING', 'VALUATION_SOURCE_QUALITY'}
    req = dict(req, required=required, requirement_reason=(
        'Exact attempted completed-price owner denies the arithmetic prerequisite; no market-price absence inferred.'
        if required else 'The V2 unavailable-price return consumes no positive valuation/denominator domain.'),
        requirement_contract_refs=['app/services/unavailable_price_valuation.py'],
        requirement_owner_contract='current-fresh-valuation-unavailable-price-v2')
    owner = state.model_dump(mode='json')
    cell = base_cell(req, ticker, ref, view.run_id, view.security_id, owner)
    if not required:
        return nonapplicable(cell, branch='PRICE_PREREQUISITE_UNAVAILABLE',
            input_refs=[state.receipt_sha256, digest(metric), view.security_sha256])
    cell.update(owner_state='DENIED', owner_decision_version=state.decision_version,
        owner_field_eligibility=state.field_eligibility,
        owner_as_of=state.observation_time.isoformat(), owner_temporal_scope=state.temporal_provenance,
        input_refs=[state.receipt_sha256, state.planner_slot_ref, state.request_ref,
                    state.source_receipt_ref, *state.attempt_refs],
        denial_reason_codes=[state.reason_code], scope_level='METRIC_SCOPED')
    return finish(cell)
