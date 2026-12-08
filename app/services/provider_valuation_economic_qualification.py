"""Downstream use qualification; provider observations remain immutable.

A provider ratio and a local price/denominator quotient need not share a date,
share class or adjustment basis. A difference alone is neither an arithmetic
error nor authority to replace the reported ratio. A contradictory sign or a
nonpositive latest reported equity is, however, an unresolved economic-use
limitation until those bases are reconciled. This owner grants no new use to
official filing multiples and never suppresses an independent qualified method.
"""
from copy import deepcopy
from datetime import date
from math import isfinite

from app.services.unified_snapshot_contract import digest

CONTRACT = 'provider-valuation-economic-qualification-v1'
DECISION = 'provider-valuation-economic-decision-v1'
REFERENCE_ONLY = 'REFERENCE_ONLY_UNRESOLVED_CONFLICT'
MODEL_CONTEXT = 'provider-valuation-economic-model-context-v1'


def _number(value):
    return value if isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value) else None


def _date(value):
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def _latest_equity(view):
    """Issuer-level sign caution, not an owned common-share denominator."""
    scope = view.denominator_scope_receipt or {}
    raw = scope.get('raw_source_projection') or {}
    if not raw:
        return []
    for receipt in (scope, raw):
        if receipt.get('receipt_sha256') != digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'}):
            raise ValueError('valuation_economic_source_receipt_binding')
    if scope.get('security_sha256') != view.security_sha256 or raw.get('security_sha256') != view.security_sha256:
        raise ValueError('valuation_economic_source_security_binding')
    observations = []
    cutoff = _date(str(scope.get('source_cutoff', view.price_session))[:10]) or view.price_session
    for item in raw.get('candidate_occurrences', ()):
        if item.get('metric') != 'common_equity' or item.get('unit') != view.currency:
            continue
        source = item.get('source_occurrence') or {}
        end, filed, value = _date(source.get('end')), _date(source.get('filed')), _number(source.get('val'))
        if (value is None or end is None or filed is None or source.get('start')
                or end > view.price_session or filed > cutoff or not source.get('accn')):
            continue
        observations.append(dict(value=value, currency=view.currency, period_end=end.isoformat(),
            publication_date=filed.isoformat(), filing_accession=source['accn'],
            semantic=item.get('semantic'), source_sha256=item['raw_sha256'],
            occurrence_sha256=digest(item), security_basis=item.get('security_basis'),
            role='ISSUER_REPORTED_SIGN_CONTEXT_NOT_OWNED_PER_SHARE_DENOMINATOR'))
    if not observations:
        return []
    latest = max((r['period_end'], r['publication_date']) for r in observations)
    return sorted((r for r in observations if (r['period_end'], r['publication_date']) == latest),
                  key=lambda r: r['occurrence_sha256'])


def derive(view):
    reference = view.provider_reference_context or {}
    equity = _latest_equity(view)
    source_binding = dict(ticker=view.ticker, security_id=view.security_id, run_id=view.run_id,
        security_sha256=view.security_sha256, financial_projection_sha256=view.financial_projection_sha256,
        price_context_sha256=view.price_context_sha256, price=view.price,
        price_session=str(view.price_session), price_basis=view.price_basis,
        provider_reference_sha256=digest(reference),
        denominator_scope_sha256=digest(view.denominator_scope_receipt),
        native_snapshot_sha256=[m.native_snapshot.snapshot_sha256 for m in view.metrics if m.native_snapshot is not None])
    decisions = []
    for metric in view.metrics:
        native = metric.native_snapshot
        if native is None:
            continue
        direct = [r for r in reference.get('direct', ()) if r.get('metric') == metric.metric]
        reasons, diagnostics = [], {}
        if native.display_eligible:
            # A separate direct field can use another period/share basis. Its
            # sign alone is not proof that an atomic provider ratio is wrong.
            if any(_number(r.get('value')) is not None and r['value'] <= 0
                   and r.get('own_denominator_basis_resolved') is True
                   and r.get('period_end') is not None
                   and r['period_end'] == native.underlying_denominator_period for r in direct):
                reasons.append('POSITIVE_PROVIDER_MULTIPLE_WITH_NONPOSITIVE_DIRECT_DENOMINATOR')
            if metric.metric == 'PBR' and any(r['value'] <= 0 for r in equity):
                reasons.append('POSITIVE_PROVIDER_PBR_WITH_NONPOSITIVE_REPORTED_EQUITY')
                diagnostics['reported_equity'] = equity
            if reasons:
                reasons.append('PERIOD_SECURITY_AND_ADJUSTMENT_BASIS_NOT_RECONCILED')
        if direct:
            diagnostics['provider_direct'] = deepcopy(direct)
            if native.display_eligible and any(_number(r.get('value')) is not None and r['value'] <= 0 for r in direct):
                diagnostics['direct_sign_caution'] = 'NONPOSITIVE_DIRECT_FIELD_WITH_UNESTABLISHED_PERIOD_OR_SHARE_EQUIVALENCE'
            # This diagnostic does not select a winner or impose a discrepancy threshold.
            price = _number(view.price)
            diagnostics['quote_comparison'] = [dict(
                denominator_ref=r['ref_id'], provider_multiple=native.value,
                reference_quote_quotient=price / r['value'],
                scope='DIAGNOSTIC_ONLY_NOT_SAME_BASIS_RECOMPUTATION',
                arithmetic_error_proven=False, replacement_ratio_authorized=False)
                for r in direct if price is not None and price > 0 and _number(r.get('value')) is not None
                and r['value'] > 0 and isfinite(price / r['value'])]
        eligible = bool(native.display_eligible and not reasons)
        value = dict(contract=DECISION, ticker=view.ticker, security_id=view.security_id,
            run_id=view.run_id, metric=metric.metric,
            fact_ref=f'current-valuation:{view.security_id}:{metric.metric}',
            native_snapshot_sha256=native.snapshot_sha256, raw_sha256=native.raw_sha256,
            source_binding_sha256=digest(source_binding), value=native.value,
            display_eligible=native.display_eligible, judgment_eligible=eligible,
            new_buyer_valuation_context_eligible=eligible, holder_valuation_context_eligible=eligible,
            overall_direction_use=False, status=REFERENCE_ONLY if reasons else
                'JUDGMENT_ELIGIBLE' if eligible else 'UNAVAILABLE_PROVIDER_SOURCE',
            reason_codes=reasons, diagnostics=diagnostics)
        decisions.append(dict(value, decision_sha256=digest(value)))
    receipt = dict(contract=CONTRACT, **source_binding, decisions=decisions,
        original_snapshot_mutated=False, arithmetic_error_proven=False,
        independent_official_methods_requalified=False, overall_direction_use=False)
    return dict(receipt, receipt_sha256=digest(receipt))


def attach(view):
    """Only fresh builders opt in; absent legacy fields serialize identically."""
    if not any(m.native_snapshot is not None for m in view.metrics):
        return view
    value = view.model_dump(mode='json')
    value['economic_qualification'] = derive(view)
    return type(view).model_validate(value)


def verify_view(view):
    receipt = view.economic_qualification
    if receipt is not None and receipt != derive(view):
        raise ValueError('valuation_economic_qualification_binding')
    return receipt


def decision_for(view, metric):
    receipt = verify_view(view)
    return next((r for r in (receipt or {}).get('decisions', ()) if r['metric'] == metric), None)


def validate_context_row(row, binding):
    decision = row.get('economic_qualification')
    if decision is None:
        if 'judgment_eligible' in row:
            raise ValueError('valuation_economic_decision_required')
        return
    eligible = decision.get('display_eligible') is True and not decision.get('reason_codes')
    state = REFERENCE_ONLY if decision.get('reason_codes') else (
        'JUDGMENT_ELIGIBLE' if eligible else 'UNAVAILABLE_PROVIDER_SOURCE')
    if (decision.get('contract') != DECISION
            or decision.get('decision_sha256') != digest({k: v for k, v in decision.items() if k != 'decision_sha256'})
            or decision.get('metric') != row['metric']
            or decision.get('native_snapshot_sha256') != row['snapshot_sha256']
            or decision.get('judgment_eligible') is not row.get('judgment_eligible')
            or decision.get('status') != state or decision.get('overall_direction_use') is not False
            or any(decision.get(key) is not eligible for key in ('judgment_eligible',
                'new_buyer_valuation_context_eligible', 'holder_valuation_context_eligible'))):
        raise ValueError('valuation_economic_context_binding')
    if binding is not None:
        fact, registry = binding['fact'], binding['registry']
        native = fact.get('provider_snapshot') or {}
        if (decision['fact_ref'] != row['fact_ref'] or decision['value'] != row['value']
                or fact.get('economic_qualification') != decision
                or registry.get('judgment_eligible') is not decision['judgment_eligible']
                or registry.get('economic_qualification_sha256') != decision['decision_sha256']
                or (decision.get('ticker'), decision.get('security_id'), decision.get('run_id')) !=
                   (fact.get('ticker'), native.get('canonical_security_id'), native.get('run_id'))):
            raise ValueError('valuation_economic_fact_binding')


def eligible_context_refs(context):
    return {r['fact_ref'] for r in context.metric_states
            if r['fact_ref'] is not None and r.get('judgment_eligible', True)}


def limitation_text(decision):
    if decision is None or decision['status'] != REFERENCE_ONLY:
        return None
    if 'POSITIVE_PROVIDER_PBR_WITH_NONPOSITIVE_REPORTED_EQUITY' in decision['reason_codes']:
        return '참조 전용 · 공시 비양수 자본과 산정 기준이 해소되지 않아 저평가·매수·보유 판단에서 제외'
    return '참조 전용 · 공급자 배수와 분모의 부호·기준 상충이 해소되지 않아 판단에서 제외'


def display_restricted_refs(roles, receipt):
    """Do not promote this owner's judgment-only denial to a display denial."""
    decisions = {r['decision_sha256']: r for r in receipt['decisions']}
    restricted = set()
    for role in roles:
        decision = decisions.get(role.get('owner_ref'))
        reference_only = (role.get('owner_contract') == DECISION and decision is not None
            and decision['status'] == REFERENCE_ONLY and decision['display_eligible']
            and role.get('scope', role.get('scope_level')) == 'METRIC_SCOPED'
            and set(role.get('affected_metric_refs', ())) == {decision['fact_ref']}
            and sorted(role.get('reason_codes', ())) == sorted(decision['reason_codes']))
        if not reference_only:
            restricted.update(role.get('affected_metric_refs', ()))
    return restricted


def model_context(receipt, *, blocked_refs=()):
    """Project use-qualified diagnostics without leaking explicitly denied refs.

    Reference-only is a judgment restriction, not a display restriction. A
    separate source-use denial must also remove its value from nested context.
    This is a new projection with the original receipt hash, never a rewritten
    provider snapshot or economic-owner receipt.
    """
    if receipt is None:
        return None
    if (receipt.get('contract') != CONTRACT
            or receipt.get('receipt_sha256') != digest({k: v for k, v in receipt.items() if k != 'receipt_sha256'})):
        raise ValueError('valuation_economic_model_source_receipt')
    blocked = set(blocked_refs)
    decisions = []
    redacted = set()
    for original in receipt['decisions']:
        row = deepcopy(original)
        row['source_decision_sha256'] = row.pop('decision_sha256')
        row['contract'] = 'provider-valuation-economic-model-decision-v1'
        denied = blocked.intersection((row['fact_ref'], row['native_snapshot_sha256'], row['raw_sha256']))
        diagnostics = row['diagnostics']
        direct = diagnostics.get('provider_direct', [])
        diagnostics['provider_direct'] = [item for item in direct if not denied and item['ref_id'] not in blocked]
        redacted.update(item['ref_id'] for item in direct if denied or item['ref_id'] in blocked)
        if not any(_number(item.get('value')) is not None and item['value'] <= 0
                   for item in diagnostics['provider_direct']):
            diagnostics.pop('direct_sign_caution', None)
        diagnostics['quote_comparison'] = [item for item in diagnostics.get('quote_comparison', [])
            if not denied and item['denominator_ref'] not in blocked
            and receipt['price_context_sha256'] not in blocked]
        equity = diagnostics.get('reported_equity', [])
        diagnostics['reported_equity'] = [item for item in equity if not denied and not blocked.intersection(
            (item['source_sha256'], item['occurrence_sha256'], item['filing_accession']))]
        for item in equity:
            redacted.update(blocked.intersection((item['source_sha256'], item['occurrence_sha256'], item['filing_accession'])))
        if ((equity and not diagnostics['reported_equity'])
                or direct and not diagnostics['provider_direct']):
            # The retained owner can deny judgment without disclosing the
            # hidden observation's sign or value to the model.
            if row['status'] == REFERENCE_ONLY:
                row['reason_codes'] = ['ECONOMIC_BASIS_UNRESOLVED_SOURCE_CONTEXT_RESTRICTED']
        if denied:
            redacted.update(denied)
            row.update(value=None, display_eligible=False, judgment_eligible=False,
                new_buyer_valuation_context_eligible=False, holder_valuation_context_eligible=False,
                status='SOURCE_USE_RESTRICTED', reason_codes=['EXPLICIT_SOURCE_USE_RESTRICTION'])
            row['diagnostics'] = {}
        decisions.append(row)
    value = dict(contract=MODEL_CONTEXT, ticker=receipt['ticker'], security_id=receipt['security_id'],
        run_id=receipt['run_id'], source_receipt_sha256=receipt['receipt_sha256'], decisions=decisions,
        display_restricted_refs=sorted(redacted), source_receipt_mutated=False, overall_direction_use=False)
    return dict(value, projection_sha256=digest(value))
