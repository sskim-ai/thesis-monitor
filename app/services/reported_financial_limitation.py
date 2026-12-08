"""A denial-only receipt for a verified *selected* but stale formal period.

Not an absence claim; never turns missing, corrupt, conflicting, or auxiliary
inputs into eligible financial data. Issuance is performed inside the original
bounded projector. Its consumers must still replay/validate the selected owner.
"""
from datetime import date, datetime
from zoneinfo import ZoneInfo
from app.services.unified_snapshot_contract import digest

REASON = 'EXISTING_FINANCIAL_FRESHNESS_STALE'
CONTRACT = 'selected-stale-reported-financial-limitation-v1'
PROJECTION = 'bounded-official-financial-projection-v1'


def _body(projection):
    return {k: v for k, v in projection.items() if k not in (
        'financial_staleness', 'comparison_applicability', 'statement_scope_audit')}


def _sha(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def _stale_source_denials(projection):
    """Separate a stale source from field-level comparison diagnostics.

    The bounded projector's metric-pair loop also emits PERIOD_NOT_COMPARABLE
    when a valid field has no paired observation. That is already compatible
    with a usable current source; it is not an acquisition or identity error.
    Preserve those denials, and require the original field-quality diagnostics
    before allowing them alongside a denial-only stale receipt.
    """
    denials = projection.get('denials')
    stale = {'field': 'all', 'reason': REASON}
    if not isinstance(denials, list) or denials.count(stale) != 1:
        return False
    diagnostics = projection.get('stale_reported_diagnostics')
    fields = []
    if diagnostics is not None:
        if not isinstance(diagnostics, dict):
            return False
        fields = diagnostics.get('field_quality')
        if (not isinstance(fields, list) or type(diagnostics.get('field_count')) is not int
                or diagnostics['field_count'] != len(fields)
                or type(diagnostics.get('comparison_candidate_count')) is not int
                or diagnostics['comparison_candidate_count'] < 0
                or not _sha(diagnostics.get('fields_sha256'))
                or not _sha(diagnostics.get('comparison_candidates_sha256'))
                or any(not isinstance(row, dict) or not _sha(row.get('normalized_hash'))
                    or row.get('context_eligible') is not True or row.get('quality_errors') != []
                    for row in fields)):
            return False
    metrics = {row.get('metric') for row in fields}
    return all(row == stale or (
        isinstance(row, dict) and set(row) == {'field', 'reason'}
        and row['reason'] == 'PERIOD_NOT_COMPARABLE' and row['field'] != 'all'
        and row['field'] in metrics) for row in denials)


def issue(projection, *, market, cutoff, cadence_days):
    p = _body(projection)
    # Only the actual stale source branch. Existing field comparison denials
    # remain recorded; other source/quality failures retain their original gate.
    if (p.get('contract') != PROJECTION or not p.get('ticker') or not _sha(p.get('plan_sha256'))
            or not _stale_source_denials(p)
            or p.get('latest_selected_period_unavailable') is not False
            or p.get('context_eligible') is not False or p.get('direction_eligible') is not False
            or p.get('valuation_eligible') is not False or p.get('production_persistence') is not False
            or any(p.get(k) != [] for k in ('fields', 'comparisons', 'comparison_candidates', 'quality_bundles'))
            or p.get('purpose_reconciliation') is not None
            or (p.get('acquisition_denial_reconciliation') or {}).get('effective_denials')):
        return None
    if market not in ('kr', 'us') or type(cadence_days) is not int or cadence_days <= 0:
        raise ValueError('stale_reporting_age_policy_invalid')
    instant = datetime.fromisoformat(cutoff)
    if instant.utcoffset() is None:
        raise ValueError('stale_reporting_cutoff_aware_required')
    freshness = p.get('freshness') or {}
    if (freshness.get('full_financial_freshness') != 'stale'
            or freshness.get('full_financial_availability') != 'full'
            or not freshness.get('latest_full_period') or not freshness.get('latest_full_filing_date')):
        return None
    period = date.fromisoformat(freshness['latest_full_period'])
    filing = date.fromisoformat(freshness['latest_full_filing_date'])
    local_day = instant.astimezone(ZoneInfo('Asia/Seoul' if market == 'kr' else 'America/New_York')).date()
    age = (local_day - period).days
    if not period <= filing <= local_day or age <= cadence_days:
        return None
    # FPI completeness can report a bounded inspection with other uninspected
    # filings. Preserve its reasons; never claim complete disclosure coverage.
    complete = p.get('source_completeness')
    if complete is not None:
        if (complete.get('state') != 'QUALIFIED_FIELDS_PRESENT'
                or complete.get('current_generation_eligible') is False
                or type(complete.get('financial_fact_count')) is not int
                or complete['financial_fact_count'] <= 0
                or complete.get('receipt_sha256') != digest({k:v for k,v in complete.items() if k != 'receipt_sha256'})
                or complete.get('documents_sha256') != digest(p.get('fpi_purpose', {}).get('documents'))):
            return None
    receipt = dict(contract=CONTRACT, reason=REASON, market=market, ticker=p['ticker'],
        plan_sha256=p['plan_sha256'], projection_body_sha256=digest(p), cutoff=cutoff,
        market_date=local_day.isoformat(), selected_period=period.isoformat(), filing_date=filing.isoformat(),
        age_days=age, cadence_days=cadence_days, disclosure_coverage_complete=False,
        source_completeness_sha256=complete['receipt_sha256'] if complete is not None else None,
        directional_use_allowed=False, valuation_denominator_allowed=False, numerical_context_allowed=False)
    return dict(receipt, receipt_sha256=digest(receipt))


def verified(projection):
    receipt = projection.get('financial_staleness')
    if receipt is None:
        return None
    if (not isinstance(receipt, dict) or receipt.get('contract') != CONTRACT
            or issue(projection, market=receipt['market'], cutoff=receipt['cutoff'],
                     cadence_days=receipt['cadence_days']) != receipt):
        raise ValueError('stale_financial_limitation_changed')
    return receipt


def bound_quality(projection, quality):
    """Check the denial branch, not a replacement for selected-owner replay."""
    limited = verified(projection)
    if limited is None:
        return None
    r = quality['receipt']
    a = r.get('comparison_applicability') or {}
    if (quality['fact'] is not None or r.get('ticker') != limited['ticker'] or r.get('state') != 'not_applicable'
            or r.get('directional_use_allowed') is not False or r.get('security_valuation_transfer') is not False
            or r.get('projection_sha256') != digest(projection)
            or r.get('receipt_sha256') != digest({k:v for k,v in r.items() if k!='receipt_sha256'})
            or a != projection.get('comparison_applicability')
            or a.get('financial_staleness_sha256') != limited['receipt_sha256']
            or a.get('state') != 'QUALITY_NOT_APPLICABLE_NO_DIRECTIONAL_COMPARISON'
            or a.get('reasons') != [REASON]):
        raise ValueError('stale_financial_quality_binding_mismatch')
    return limited
