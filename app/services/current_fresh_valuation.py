"""Detached current-security valuation presentation over the existing owner.

No fetch, cache, persisted multiple, currency conversion or issuer bridge is
used here. A reported-business projection does not confer denominator rights.
"""

from datetime import date, datetime
from math import isfinite
import json
from typing import Literal

import httpx
from pydantic import Field, model_validator, model_serializer

from app.models.financial import FinancialSnapshot
from app.models.security import SecurityMaster
from app.schemas.thesis import ValuationSnapshot
from app.services.unified_snapshot_contract import ContractModel, digest
from app.services.provider_native_valuation_snapshot import (
    INPUT_CONTRACT, ProviderNativeValuationSnapshot, derive_provider_snapshots,
    ProviderNativeForwardValuationSnapshot, derive_forward_snapshot, provider_reference_context,
)
from app.services.security_valuation_basis import (
    SecurityValuationBasisReceipt, UnavailableState, candidate_inventory,
    unavailable_state, unresolved_basis,
)
from app.services.valuation_snapshot_service import (
    ValuationSnapshotService, _resolve_per_share_basis_context,
)


class CurrentMultiple(ContractModel):
    metric: Literal['PER', 'PBR', 'fPER', 'FORWARD_PE']
    status: Literal['UNAVAILABLE', 'NOT_MEANINGFUL', 'QUALIFIED']
    ownership_state: Literal['QUALIFIED', 'NOT_MEANINGFUL', 'QUALIFIED_PROVIDER_LATEST_SNAPSHOT', 'QUALIFIED_PROVIDER_FORWARD_PE_SNAPSHOT_UNSPECIFIED_HORIZON', 'QUALIFIED_PROVIDER_NATIVE_FY1_FORWARD_PE'] | UnavailableState | None = None
    value: float | None = Field(default=None, allow_inf_nan=False)
    numerator: float = Field(gt=0, allow_inf_nan=False)
    numerator_role: Literal['CURRENT_PRICE', 'CURRENT_PRICE_CONTEXT_ONLY'] = 'CURRENT_PRICE'
    denominator: float | None = Field(default=None, allow_inf_nan=False)
    denominator_period: str | None = None
    estimate_horizon: str | None = None
    publication_date: str | None = None
    latest_published: bool = False
    source_method: str
    input_hashes: tuple[str, ...]
    denial_reason: str | None
    display_eligible: bool = False
    entry_use_eligible: bool = False
    overall_direction_use: Literal[False] = False
    native_snapshot: ProviderNativeForwardValuationSnapshot | ProviderNativeValuationSnapshot | None = None

    @model_validator(mode='after')
    def owned_metric_state(self):
        if self.native_snapshot is not None:
            snapshot = type(self.native_snapshot).model_validate(self.native_snapshot.model_dump(mode='json'))
            qualified = snapshot.display_eligible
            expected = snapshot.state if qualified else unavailable_state(metric=self.metric, reason=snapshot.state)
            if self.ownership_state is not None and self.ownership_state != expected:
                raise ValueError('valuation_ownership_state_mismatch')
            object.__setattr__(self, 'ownership_state', expected)
            if (self.metric != snapshot.metric or self.value != snapshot.value
                    or self.status != ('QUALIFIED' if qualified else 'UNAVAILABLE')
                    or self.source_method != 'provider_native_latest_snapshot'
                    or self.display_eligible != qualified or self.entry_use_eligible
                    or self.numerator_role != 'CURRENT_PRICE_CONTEXT_ONLY'
                    or self.denominator is not None or self.denominator_period is not None
                    or self.estimate_horizon is not None or self.latest_published
                    or self.publication_date is not None
                    or self.denial_reason != (None if qualified else snapshot.state)
                    or self.input_hashes != (snapshot.snapshot_sha256, snapshot.raw_sha256, snapshot.source_receipt_sha256)):
                raise ValueError('valuation_atomic_snapshot_scope_mismatch')
            return self
        if self.metric == 'FORWARD_PE':
            raise ValueError('forward_pe_requires_atomic_provider_owner')
        expected = (unavailable_state(metric=self.metric, reason=self.denial_reason or '')
                    if self.status == 'UNAVAILABLE' else self.status)
        if self.ownership_state is not None and self.ownership_state != expected:
            raise ValueError('valuation_ownership_state_mismatch')
        object.__setattr__(self, 'ownership_state', expected)
        if (not self.input_hashes or any(len(h) != 64 or any(c not in '0123456789abcdef' for c in h)
                                       for h in self.input_hashes)):
            raise ValueError('valuation_source_binding_required')
        if self.status == 'UNAVAILABLE':
            if self.value is not None or self.display_eligible or self.entry_use_eligible or not self.denial_reason:
                raise ValueError('valuation_unavailable_state_inconsistent')
        else:
            if not self.latest_published or not self.publication_date or not self.denominator_period:
                raise ValueError('valuation_current_denominator_metadata_required')
            date.fromisoformat(self.publication_date)
            if self.status == 'QUALIFIED':
                if self.value is None or self.value <= 0 or not self.display_eligible or self.denial_reason:
                    raise ValueError('valuation_qualified_state_inconsistent')
            elif (self.value is not None or self.denominator is None or self.denominator > 0
                  or not self.display_eligible or self.entry_use_eligible):
                raise ValueError('valuation_nm_requires_nonpositive_denominator')
            if self.metric == 'fPER' and not self.estimate_horizon:
                raise ValueError('valuation_forward_horizon_required')
        if self.numerator_role == 'CURRENT_PRICE_CONTEXT_ONLY' and self.entry_use_eligible:
            raise ValueError('native_multiple_has_no_owned_current_price_arithmetic')
        if (self.source_method == 'finnhub_native_current_metric' and self.status != 'UNAVAILABLE'
                and self.numerator_role != 'CURRENT_PRICE_CONTEXT_ONLY'):
            raise ValueError('native_multiple_must_preserve_provider_price_scope')
        return self


class CurrentValuationView(ContractModel):
    contract: Literal['current-fresh-valuation-view-v1'] = 'current-fresh-valuation-view-v1'
    ticker: str
    security_id: str
    run_id: str
    currency: str
    price: float = Field(gt=0, allow_inf_nan=False)
    price_session: date
    price_basis: str
    price_context_sha256: str
    security_sha256: str
    financial_projection_sha256: str
    owner_output_sha256: str
    metrics: tuple[CurrentMultiple, ...]
    historical_distribution: Literal['UNAVAILABLE_NO_CURRENT_COMPATIBLE_OWNER', 'QUALIFIED_METHOD_SPECIFIC_WEEKLY_PIT'] = 'UNAVAILABLE_NO_CURRENT_COMPATIBLE_OWNER'
    overall_direction_use: Literal[False] = False
    unadjusted_price_binding: dict | None = None
    denominator_scope_receipt: dict | None = None
    security_basis_receipt: SecurityValuationBasisReceipt | None = None
    denominator_candidate_inventory: tuple[dict, ...] = ()
    provider_reference_context: dict | None = None
    official_per_share: dict | None = None
    retained_multiple_history: dict | None = None
    independent_filing_denominators: dict | None = None
    economic_qualification: dict | None = None

    @model_serializer(mode='wrap')
    def omit_absent_provider_reference(self, handler):
        result = handler(self)
        if self.provider_reference_context is None:
            result.pop('provider_reference_context', None)
        for name in ('official_per_share', 'retained_multiple_history', 'independent_filing_denominators',
                     'economic_qualification'):
            if getattr(self, name) is None:
                result.pop(name, None)
        return result

    @model_validator(mode='after')
    def basis_receipt_binding(self):
        independent = self.independent_filing_denominators
        if independent is not None:
            if (self.price is not None or independent.get('contract') != 'independent-filing-denominator-owner-v1'
                    or independent.get('receipt_sha256') != digest({k:v for k,v in independent.items() if k != 'receipt_sha256'})
                    or (independent.get('ticker'), independent.get('run_id'), independent.get('security_sha256'),
                        independent.get('source_price_context_sha256'), independent.get('financial_projection_sha256')) !=
                       (self.ticker, self.run_id, self.security_sha256, self.price_context_sha256, self.financial_projection_sha256)
                    or any(row.get('quote_basis_comparable') or row.get('simple_multiple') is not None
                           for row in independent.get('methods', {}).values())):
                raise ValueError('independent_filing_denominator_source_binding')
        receipt = self.security_basis_receipt
        if receipt is not None:
            if (receipt.ticker != self.ticker or receipt.run_id != self.run_id
                    or receipt.monitored_security_id != self.security_id
                    or receipt.security_sha256 != self.security_sha256
                    or receipt.price_sha256 != self.price_context_sha256
                    or receipt.currency != self.currency or receipt.as_of != self.price_session
                    or receipt.price_adjustment_basis != self.price_basis
                    or receipt.candidate_inventory_sha256 != digest(self.denominator_candidate_inventory)):
                raise ValueError('valuation_view_basis_binding_mismatch')
            official = self.official_per_share or {}
            selected = {r['occurrence_id'] for r in self.denominator_candidate_inventory if r['selected']}
            if selected != {ref for method in official.values() if method['qualified'] for ref in method['occurrence_ids']}:
                raise ValueError('official_denominator_selected_occurrence_mismatch')
            for method in official.values():
                if method['qualified'] and (not method['occurrence_ids'] or not method['evidence_refs']
                        or method['value'] is None or not method['period_end'] or not method['publication_date']):
                    raise ValueError('official_denominator_lineage_missing')
                comparable = method.get('quote_basis_comparable',False)
                if comparable and (not method['qualified'] or method['currency'] != self.currency
                        or not method.get('price_basis_evidence')):
                    raise ValueError('official_denominator_quote_basis_unproven')
                quote = method.get('price_basis_evidence') or {}
                numerator = self.price
                if 'numerator' in quote:
                    numerator = quote['numerator']
                    if (self.currency != 'KRW' or quote.get('method') != 'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK'
                            or quote.get('price_basis') != 'regular_close'
                            or quote.get('quote_session') != self.price_session.isoformat()
                            or isinstance(numerator, bool) or not isinstance(numerator, (float,int))
                            or not isfinite(numerator) or numerator <= 0):
                        raise ValueError('official_denominator_independent_quote_unproven')
                expected = numerator / method['value'] if comparable and method['value'] > 0 else None
                if expected != method.get('simple_multiple'):
                    raise ValueError('official_denominator_simple_multiple_mismatch')
            if any(metric.status != 'UNAVAILABLE' and metric.native_snapshot is None for metric in self.metrics):
                raise ValueError('valuation_unresolved_basis_cannot_display_number')
        for metric in self.metrics:
            if metric.native_snapshot is not None:
                native = metric.native_snapshot
                if (native.run_id != self.run_id or native.security_sha256 != self.security_sha256
                        or native.canonical_security_id != self.security_id
                        or native.requested_security_id != self.ticker):
                    raise ValueError('valuation_native_view_binding_mismatch')
        ref = self.provider_reference_context
        if ref is not None:
            native = [m.native_snapshot for m in self.metrics
                      if m.metric in ('PER','PBR') and m.native_snapshot is not None]
            if (ref.get('scope') != 'PROVIDER_NATIVE_REFERENCE_NOT_OWN_DENOMINATOR'
                    or ref.get('overall_direction_use') is not False
                    or (ref.get('ticker'),ref.get('security_id'),ref.get('run_id'),
                        ref.get('currency'),ref.get('as_of')) != (self.ticker,self.security_id,
                            self.run_id,self.currency,self.price_session.isoformat())
                    or len(native)!=2 or ref.get('snapshot_sha256') != [s.snapshot_sha256 for s in native]
                    or any(s.security_identity_receipt.get('status') != 'QUALIFIED_EXACT_SECURITY'
                           or s.provider != ref.get('provider')
                           or s.raw_sha256 != ref.get('raw_sha256')
                           or s.source_receipt_sha256 != ref.get('source_receipt_sha256') for s in native)):
                raise ValueError('valuation_provider_reference_binding_mismatch')
        if self.economic_qualification is not None:
            from app.services.provider_valuation_economic_qualification import verify_view
            verify_view(self)
        return self


def derive_current_valuation(*, ticker, run_id, security, price, projection, issuer_bridge=None,
                             native_input=None, unadjusted_price_binding=None, denominator_source_inputs=None,
                             price_state=None, price_basis_series=None, retained_history=None,
                             stale_selected_financial_owner=None, stale_current_financial_parent=None,
                             stale_current_purpose_intake=None):
    if security['ticker'] != ticker or not security.get('canonical_security_id'):
        raise ValueError('valuation_security_identity_mismatch')
    unavailable = price_state is not None and price_state['state'] != 'AVAILABLE'
    if not unavailable and (price.get('contract') != 'current-price-context-v1' or not price.get('currency')
            or isinstance(price.get('current_price'), bool) or not price.get('current_price')):
        raise ValueError('valuation_current_price_missing')
    from app.services.reported_financial_limitation import verified as verified_staleness
    stale = verified_staleness(projection) if issuer_bridge is None else None
    if stale is not None:
        if (issuer_bridge is not None or stale_selected_financial_owner is None
                or denominator_source_inputs is None or
                denominator_source_inputs['plan']['run_id'] != run_id or
                denominator_source_inputs['plan']['security'] != security or
                stale['plan_sha256'] != digest(denominator_source_inputs['plan']) or
                stale['ticker'] != ticker):
            raise ValueError('stale_financial_valuation_original_owner_required')
        from app.services.selected_financial_owner import validate
        validate(stale_selected_financial_owner, projection=projection, facts=[], bridge=None,
            current_financial_parent=stale_current_financial_parent,
            current_purpose_intake=stale_current_purpose_intake)
        # Independently qualified provider ratios remain as before. Stale
        # statements cannot supply an official or reconstructed denominator.
        denominator_source_inputs = None
        retained_history = None
    elif stale_selected_financial_owner is not None or stale_current_financial_parent is not None or stale_current_purpose_intake is not None:
        raise ValueError('stale_financial_valuation_scope_mismatch')
    if issuer_bridge is not None:
        if (issuer_bridge.get('status') != 'PASS' or issuer_bridge.get('security_ticker') != ticker
                or issuer_bridge.get('monitored_security_id') != security['canonical_security_id']
                or issuer_bridge.get('security_valuation_transfer') is not False
                or issuer_bridge.get('SECURITY_PER_SHARE_BRIDGE_ELIGIBLE') is not False
                or issuer_bridge.get('SECURITY_VALUATION_BRIDGE_ELIGIBLE') is not False
                or issuer_bridge.get('receipt_sha256') != digest({k: v for k, v in issuer_bridge.items()
                                                                 if k != 'receipt_sha256'})):
            raise ValueError('valuation_issuer_bridge_scope_invalid')
    elif stale is None and (not projection.get('quality_bundles') or any(
        b['source_generation_id'] != run_id or b['source_inputs']['ticker'] != ticker
        for b in projection['quality_bundles']
    )):
        raise ValueError('valuation_financial_generation_or_security_mismatch')
    # The bridge may own issuer income, but never target-security denominators.
    rows = [] if issuer_bridge or stale is not None else [FinancialSnapshot.model_validate(r) for r in projection['snapshots']]
    if any(r.ticker != ticker for r in rows):
        raise ValueError('valuation_cross_security_denominator_denied')
    if unavailable:
        from app.services.unavailable_price_valuation import derive
        return derive(ticker=ticker, run_id=run_id, security=security, price=price,
            projection=projection, price_state=price_state, native_input=native_input,
            denominator_source_inputs=denominator_source_inputs, issuer_bridge=issuer_bridge)
    current_price = price['current_price']
    price_owned = price['price_basis'] in {'close', 'regular_close'}
    if unadjusted_price_binding is not None:
        binding = unadjusted_price_binding
        if (binding.get('contract') != 'fresh-unadjusted-price-equivalence-v1'
                or binding.get('ticker') != ticker or binding.get('run_id') != run_id
                or binding.get('adjusted') is not False or binding.get('price') != current_price
                or binding.get('as_of_date') != str(price['as_of_date'])
                or binding.get('quote_sha256') != digest(price) or not binding.get('source_sha256')):
            raise ValueError('valuation_unadjusted_price_binding_mismatch')
        price_owned = True
    snapshot = ValuationSnapshot(ticker=ticker, current_price=current_price, currency=price['currency'])
    basis = _resolve_per_share_basis_context(None, SecurityMaster.model_validate(security),
        price_currency=price['currency'], financial_currency=next((r.currency for r in rows if r.currency), None))

    def deny(_request):
        raise AssertionError('fresh_valuation_network_forbidden')

    owner = ValuationSnapshotService(transport=httpx.MockTransport(deny))
    owner._apply_derived_trailing(snapshot, rows, basis)
    from app.services.fresh_valuation_capability import denominator_scope
    scope = denominator_scope(projection, security=security, issuer_bridge=issuer_bridge,
                              source_inputs=denominator_source_inputs)
    from app.services.filing_per_share import official_methods
    methods = official_methods(denominator_source_inputs, scope.get('raw_source_projection'), security, price,
        issuer_bridge=issuer_bridge, identity_conflict=bool(basis.identity_warning or basis.is_depositary_security),
        price_basis_series=price_basis_series)
    if methods:
        if any(row['quote_basis_comparable'] for row in methods.values()):
            scope['source_cutoff'] = denominator_source_inputs['plan']['cutoff']
        for key, row in methods.items():
            scope['metrics'][key] = dict(status='QUALIFIED_FILING_DENOMINATOR' if row['qualified'] else 'UNAVAILABLE',
                denial_reason=None if row['qualified'] else next(iter(row['reasons']), None),
                owned_denominator_refs=row['occurrence_ids'], denial_reasons=row['reasons'],
                quote_basis_comparable=row['quote_basis_comparable'])
            if row['quote_basis_comparable'] and row['simple_multiple'] is not None:
                scope['metrics'][key]['official_calculation_sha256'] = digest(row)
        scope['receipt_sha256'] = digest({k:v for k,v in scope.items() if k!='receipt_sha256'})
    inventory = candidate_inventory(scope.get('raw_source_projection'), methods=methods)
    basis_receipt = unresolved_basis(ticker=ticker, run_id=run_id, security=security, price=price,
                                    inventory=inventory, issuer_bridge=issuer_bridge, methods=methods)
    # Native provider ratios and independently corroborated filing denominators
    # retain separate methods, dates and source evidence.
    reason = 'FRESH_REPORTED_BUSINESS_SCOPE_HAS_NO_QUALIFIED_VALUATION_DENOMINATOR'
    if not price_owned:
        reason = 'TRADED_SECURITY_UNADJUSTED_PRICE_BASIS_UNQUALIFIED'
    if basis.is_depositary_security or basis.identity_warning:
        reason = 'TRADED_SECURITY_PER_SHARE_BASIS_REQUIRES_SEPARATE_QUALIFICATION'
    if issuer_bridge:
        reason = 'ISSUER_BRIDGE_HAS_NO_SECURITY_VALUATION_AUTHORITY'
    bindings = (digest(projection), digest(price), digest(security)) + ((digest(issuer_bridge),) if issuer_bridge else ())
    if unadjusted_price_binding is not None:
        bindings += (digest(unadjusted_price_binding),)
    metrics = tuple(CurrentMultiple(metric=metric, status='UNAVAILABLE', numerator=current_price,
        source_method='existing_derived_trailing_owner_scope_checked' if metric != 'fPER' else 'no_fresh_estimate_owner',
        input_hashes=bindings, denial_reason=reason if metric != 'fPER' else 'NO_FRESH_ESTIMATE_HORIZON_PUBLICATION_CURRENTNESS')
        for metric in ('PER', 'PBR', 'fPER'))
    reference = None
    if native_input is not None and native_input.get('contract') == 'provider-native-valuation-unavailable-v1':
        if (native_input['run_id'] != run_id or native_input['security_sha256'] != digest(security)
                or native_input['reason'] not in {'UNAVAILABLE_PROVIDER_REQUEST_NOT_COMPLETED', 'UNAVAILABLE_PROVIDER_RESPONSE'}
                or len(native_input['acquisition_binding']) != 64):
            raise ValueError('native_valuation_denial_binding_mismatch')
        metrics = tuple(CurrentMultiple(metric=m.metric, status='UNAVAILABLE', numerator=current_price,
            source_method='sealed_native_valuation_acquisition_denial', input_hashes=(native_input['acquisition_binding'],),
            denial_reason=native_input['reason']) if m.metric != 'fPER' else m for m in metrics)
    elif native_input is not None and native_input.get('contract') == INPUT_CONTRACT:
        snapshots = derive_provider_snapshots(native_input, security=security, run_id=run_id)
        reference = provider_reference_context(native_input, snapshots,
            currency=price['currency'], as_of=price['as_of_date'])
        if native_input['receipt']['provider'] == 'finnhub':
            snapshots += (derive_forward_snapshot(native_input, security=security, run_id=run_id),)
        metrics = tuple(CurrentMultiple(metric=s.metric, status='QUALIFIED' if s.display_eligible else 'UNAVAILABLE',
            numerator=current_price, numerator_role='CURRENT_PRICE_CONTEXT_ONLY', value=s.value,
            source_method='provider_native_latest_snapshot', input_hashes=(s.snapshot_sha256, s.raw_sha256, s.source_receipt_sha256),
            denial_reason=None if s.display_eligible else s.state, display_eligible=s.display_eligible, native_snapshot=s)
            for s in snapshots) + ((metrics[2],) if len(snapshots) == 2 else ())
    elif (not issuer_bridge and not basis.is_depositary_security and not basis.identity_warning
            and price_owned):
        if native_input is not None:
            metrics = _native_metrics(metrics, native_input, ticker=ticker, run_id=run_id,
                                      price=price, security=security)
    view = CurrentValuationView(ticker=ticker, security_id=security['canonical_security_id'], run_id=run_id,
        currency=price['currency'], price=current_price, price_session=price['as_of_date'],
        price_basis=price['price_basis'], price_context_sha256=digest(price), security_sha256=digest(security),
        financial_projection_sha256=digest(projection), owner_output_sha256=digest(snapshot.model_dump(mode='json')),
        metrics=metrics, unadjusted_price_binding=unadjusted_price_binding, denominator_scope_receipt=scope,
        security_basis_receipt=basis_receipt, denominator_candidate_inventory=tuple(inventory),
        provider_reference_context=reference, official_per_share=methods)
    if retained_history is not None:
        from app.services.historical_valuation_service import attach_retained_history
        view = attach_retained_history(view, retained_history)
    from app.services.provider_valuation_economic_qualification import attach
    return attach(view)


def _native_metrics(metrics, inputs, *, ticker, run_id, price, security):
    """Read-only replay of the already configured Finnhub stock/metric wire.

    metricAsOf/asOfDate is source time, never replaced with the request clock.
    forwardPE alone has no owned horizon and therefore remains unavailable.
    """
    from app.services.unified_run_artifacts import sha256_bytes
    receipt, raw = inputs['receipt'], inputs['raw']
    inputs['policy'].require('finnhub')
    if (receipt.get('run_id') != run_id or receipt.get('provider') != 'finnhub'
            or receipt.get('acquisition_class') != 'FRESH_CURRENT_RUN'
            or receipt.get('security_sha256') != digest(security)
            or receipt.get('source_sha256') != sha256_bytes(raw) or receipt.get('http_status') != 200
            or receipt.get('request') != dict(method='GET', route='https://finnhub.io/api/v1/stock/metric',
                                            params={'symbol': ticker, 'metric': 'all'})):
        raise ValueError('fresh_native_valuation_receipt_mismatch')
    start, end = (datetime.fromisoformat(receipt[k]) for k in ('requested_at', 'received_at'))
    if (any(t.utcoffset() is None for t in (start, end, inputs['run_started_at'], inputs['cutoff']))
            or not inputs['run_started_at'] <= start <= end <= inputs['cutoff']):
        raise ValueError('fresh_native_valuation_receipt_time')
    payload = json.loads(raw)
    if payload.get('symbol') != ticker:
        raise ValueError('fresh_native_valuation_symbol_mismatch')
    as_of = payload.get('metricAsOf') or payload.get('asOfDate')
    native_hashes = (digest(receipt), sha256_bytes(raw))

    def unavailable(metric, reason):
        return CurrentMultiple(metric=metric.metric, status='UNAVAILABLE', numerator=metric.numerator,
            source_method='finnhub_native_current_metric', input_hashes=metric.input_hashes + native_hashes,
            denial_reason=reason)

    reason = None
    if as_of != str(price['as_of_date']):
        reason = 'NATIVE_SOURCE_ASOF_MISSING_OR_NOT_CURRENT_PRICE_SESSION'
    elif security.get('identity_quality') != 'verified' or security.get('security_type') != 'common_stock':
        reason = 'NATIVE_SECURITY_IDENTITY_UNQUALIFIED'
    elif payload.get('currency') != price['currency']:
        reason = 'NATIVE_SOURCE_CURRENCY_MISSING_OR_MISMATCH'
    elif not payload.get('shareClass') or not security.get('share_class'):
        reason = 'NATIVE_SOURCE_SHARE_CLASS_MISSING'
    elif payload.get('shareClass') != security.get('share_class'):
        reason = 'NATIVE_SOURCE_SHARE_CLASS_MISMATCH'
    elif date.fromisoformat(as_of) > inputs['cutoff'].date():
        reason = 'NATIVE_SOURCE_ASOF_AFTER_CUTOFF'
    # The configured wire has no qualified split/denominator authority adapter.
    # A fresh receipt or plausible native multiple cannot substitute for it.
    reason = reason or 'NATIVE_SECURITY_SPLIT_DENOMINATOR_AUTHORITY_OWNER_ABSENT'
    return tuple(unavailable(metric, 'NO_FRESH_ESTIMATE_HORIZON_PUBLICATION_CURRENTNESS'
        if metric.metric == 'fPER' else reason) for metric in metrics)


def verify_current_valuation(view, **inputs):
    replay = derive_current_valuation(**inputs)
    if view.economic_qualification is None:
        # A retained V1 owner is verified under the contract it originally
        # sealed. Replaying it does not retroactively issue a new use decision.
        replay = replay.model_copy(update={'economic_qualification': None})
    if view != replay:
        raise ValueError('current_valuation_replay_mismatch')
    return True


def valuation_numeric_bindings(view):
    """Use the existing valuation registry, detached from directional evidence."""
    from app.services.numeric_semantic_registry import build_numeric_registry
    from app.services.provider_valuation_economic_qualification import decision_for
    fields = {'PER': 'trailing_pe', 'PBR': 'price_to_book', 'fPER': 'forward_pe', 'FORWARD_PE': 'forward_pe'}
    result = {}
    for metric in view.metrics:
        type(metric).model_validate(metric.model_dump(mode='json'))
        if metric.status != 'QUALIFIED':
            continue
        fact = dict(fact_id=f'current-valuation:{view.security_id}:{metric.metric}', fact_type='valuation',
            ticker=view.ticker, as_of_date=metric.publication_date,
            fields={fields[metric.metric]: metric.value},
            source_method=metric.source_method, input_hashes=list(metric.input_hashes),
            current_view_sha256=digest(view.model_dump(mode='json')), overall_direction_use=False)
        if metric.native_snapshot is not None:
            fact.update(provider_snapshot=metric.native_snapshot.model_dump(mode='json'),
                        retrieval_timestamp=metric.native_snapshot.retrieval_timestamp.isoformat(),
                        metric_asof=metric.native_snapshot.metric_asof.isoformat() if metric.native_snapshot.metric_asof else None)
        rows = build_numeric_registry([fact])
        if len(rows) != 1 or not rows[0]['registered'] or rows[0]['unit'] != 'x':
            raise ValueError('current_valuation_numeric_registration_failed')
        qualification = decision_for(view, metric.metric)
        if qualification is not None:
            fact['economic_qualification'] = qualification
            rows[0].update(judgment_eligible=qualification['judgment_eligible'],
                economic_qualification_sha256=qualification['decision_sha256'])
            if not qualification['judgment_eligible']:
                # Registration still owns exact display, not economic usability.
                rows[0].update(financial_quality_state='reference_only_unresolved_conflict',
                    denial_reason='PROVIDER_ECONOMIC_BASIS_UNRESOLVED')
        result[metric.metric] = dict(fact=fact, registry=rows[0])
    return result


class OfficialCurrentMultiple(ContractModel):
    """Completed-security close divided by an independently qualified filing denominator."""
    ticker: str
    security_id: str
    run_id: str
    metric: Literal['PER', 'PBR']
    provider: Literal['sec_edgar', 'opendart']
    filing_method: str
    filing_accessions: tuple[str, ...] = Field(min_length=1)
    currency: Literal['USD', 'KRW']
    denominator_unit: Literal['USD/share', 'KRW/share']
    denominator: float = Field(gt=0, allow_inf_nan=False)
    denominator_period_start: date | None
    denominator_period_end: date
    publication_date: date
    source_cutoff: datetime
    numerator: float = Field(gt=0, allow_inf_nan=False)
    price_session: date
    price_basis: Literal['close', 'regular_close', 'adjusted_close']
    value: float = Field(gt=0, allow_inf_nan=False)
    security_basis_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    price_context_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    occurrence_ids: tuple[str, ...] = Field(min_length=1)
    evidence_refs: tuple[str, ...] = Field(min_length=1)
    price_basis_receipts: dict[str, str]
    share_basis: Literal['FILING_CONFIRMED_COMMON_SECURITY'] = 'FILING_CONFIRMED_COMMON_SECURITY'
    price_comparison_basis: Literal['MATCHED_ADJUSTED_AND_RAW_WEEKLY_OHLC',
                                    'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK'] = 'MATCHED_ADJUSTED_AND_RAW_WEEKLY_OHLC'

    @model_validator(mode='after')
    def filing_and_quote(self):
        if (self.source_cutoff.utcoffset() is None or self.price_session > self.source_cutoff.date()
                or not self.denominator_period_end <= self.publication_date <= self.source_cutoff.date()
                or self.denominator_unit != self.currency + '/share'
                or (self.provider == 'sec_edgar') != (self.currency == 'USD')
                or self.value != self.numerator / self.denominator):
            raise ValueError('official_current_multiple_basis_mismatch')
        roles = self.price_basis_receipts
        required = {'adjusted_weekly', 'unadjusted_weekly_valuation'}
        if self.price_comparison_basis == 'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK':
            if self.provider != 'opendart' or self.price_basis != 'regular_close':
                raise ValueError('official_current_kis_regular_price_mismatch')
            required.update({'adjusted_daily', 'kis_regular_daily'})
        if (not required <= roles.keys()
                or any(len(h) != 64 or any(c not in '0123456789abcdef' for c in h) for h in roles.values())):
            raise ValueError('official_current_price_role_receipts_missing')
        return self


def official_current_bindings(view):
    """Register B2 current multiples from the same sealed filing and price used by the Source view."""
    from app.services.numeric_semantic_registry import build_numeric_registry
    from app.services.unavailable_price_valuation import parse_view

    view = parse_view(view)
    scope = view.denominator_scope_receipt or {}
    basis = view.security_basis_receipt
    methods = view.official_per_share or {}
    if (not methods or view.price is None or not scope.get('source_cutoff') or basis is None
            or basis.status != 'METHOD_SPECIFIC_PRICE_BASIS_QUALIFIED'
            or basis.denominator_adjustment_basis != 'AS_REPORTED_FILING_SHARE_BASIS'
            or basis.corporate_action_split_basis not in {'MATCHED_ADJUSTED_AND_RAW_WEEKLY_OHLC',
                                                         'KIS_REGULAR_DAILY_WITH_KIWOOM_RAW_WEEK'}):
        return {}
    # The existing financial scope receipt binds its actual financial plan cutoff.
    # Older stored scopes keep their original, provider-only current fact set.
    raw = scope.get('raw_source_projection') or {}
    if (scope.get('ticker') != view.ticker or scope.get('security_sha256') != view.security_sha256
            or scope.get('projection_sha256') != view.financial_projection_sha256
            or raw.get('security_sha256') != view.security_sha256
            or scope.get('receipt_sha256') != digest({k:v for k,v in scope.items() if k != 'receipt_sha256'})):
        return {}
    selected = {r['occurrence_id']: r for r in view.denominator_candidate_inventory if r['selected']}
    view_hash = digest(view.model_dump(mode='json'))
    result = {}
    for metric, semantic in (('PER','trailing_pe'), ('PBR','price_to_book')):
        row = methods.get(metric) or {}
        refs = row.get('occurrence_ids') or []
        scope_metric = scope.get('metrics', {}).get(metric, {})
        quote = row.get('price_basis_evidence') or {}
        if (not row.get('qualified') or not row.get('quote_basis_comparable') or row.get('simple_multiple') is None
                or row['value'] <= 0 or not refs or row.get('currency') != view.currency
                or scope_metric.get('status') != 'QUALIFIED_FILING_DENOMINATOR'
                or scope_metric.get('quote_basis_comparable') is not True
                or scope_metric.get('official_calculation_sha256') != digest(row)
                or scope_metric.get('owned_denominator_refs') != refs
                or not set(refs) <= selected.keys()
                or not set(row['evidence_refs']) <= set(basis.provenance_refs)
                or quote.get('method') != basis.corporate_action_split_basis
                or quote.get('quote_session') != view.price_session.isoformat()
                or not quote.get('source_sha256') or not set(quote['source_sha256']) <= set(basis.provenance_refs)):
            continue
        occurrences = [selected[r] for r in refs]
        if (any(r.get('security_class_dimensions') != 'FILING_CONFIRMED_COMMON_SECURITY'
                or r.get('split_basis') != basis.denominator_adjustment_basis or not r.get('filing_accession')
                or not r.get('publication_date') or not r.get('period_end') for r in occurrences)
                or max(r['publication_date'] for r in occurrences) != row['publication_date']
                or max(r['period_end'] for r in occurrences) != row['period_end']):
            continue
        # EPS rows already carry their unit (DART tags the per-share amount
        # in won). The PBR producer verified the parent equity and ordinary
        # end-share units in the SEC or DART statement before issuing the row.
        if metric == 'PER' and row['method'] == 'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS':
            if raw.get('provider') != 'opendart' or row['currency'] != 'KRW':
                continue
            # FY plus current YTD less prior YTD: each distinct duration
            # must contribute both ordinary earnings in won and a share weight.
            spans = {}
            for r in occurrences:
                spans.setdefault((r['period_start'], r['period_end']), []).append((r['metric'], r['currency_unit']))
            required = {('ordinary_attributable_profit', 'KRW'), ('weighted_average_shares', 'shares')}
            if len(spans) != 3 or any(len(units) != 2 or set(units) != required for units in spans.values()):
                continue
        elif metric == 'PER':
            unit = row['currency'] if raw.get('provider') == 'opendart' else row['currency'] + '/shares'
            if any(r.get('currency_unit') != unit for r in occurrences):
                continue
        elif not any(r.get('currency_unit') == row['currency'] and r.get('metric') in
                     ('common_equity', 'owners_parent_equity') for r in occurrences):
            continue
        try:
            proof = OfficialCurrentMultiple(ticker=view.ticker, security_id=view.security_id, run_id=view.run_id,
                provider=raw['provider'], metric=metric, filing_method=row['method'],
                filing_accessions=sorted({r['filing_accession'] for r in occurrences}),
                currency=view.currency, denominator_unit=view.currency+'/share', denominator=row['value'],
                denominator_period_start=row.get('period_start'), denominator_period_end=row['period_end'],
                publication_date=row['publication_date'], source_cutoff=scope['source_cutoff'],
                numerator=quote.get('numerator', view.price), price_session=view.price_session,
                price_basis=quote.get('price_basis', view.price_basis),
                price_comparison_basis=quote['method'], value=row['simple_multiple'],
                security_basis_sha256=basis.basis_sha256,
                price_context_sha256=view.price_context_sha256, occurrence_ids=refs,
                evidence_refs=row['evidence_refs'], price_basis_receipts=quote.get('role_receipts', {}))
        except (KeyError, ValueError):
            continue
        fact = dict(fact_id=f'official-current-valuation:{view.security_id}:{metric}', fact_type='valuation',
            ticker=view.ticker, as_of_date=view.price_session.isoformat(), fields={semantic:proof.value},
            official_current_multiple=proof.model_dump(mode='json'), source_method='OFFICIAL_CURRENT_MULTIPLE',
            current_view_sha256=view_hash, overall_direction_use=False)
        registry = build_numeric_registry([fact])
        if len(registry) != 1 or not registry[0]['registered'] or registry[0]['unit'] != 'x':
            raise ValueError('official_current_multiple_registration_failed')
        result[metric] = dict(fact=fact, registry=registry[0])
    return result
