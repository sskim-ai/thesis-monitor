"""Same-filing per-share observations for business context, never valuation.

Companyfacts does not establish the traded share class or a TTM/FY1 basis.
The current filing's comparative column is the only prior vintage admitted here.
This owner is separate from the existing revenue/income comparison owner.
"""
from calendar import monthrange
from copy import deepcopy
from datetime import date
import math

from app.services.unified_snapshot_contract import digest

CONTRACT = 'sec-same-filing-per-share-business-context-v1'
SPECS = {
    'EarningsPerShareBasic': ('basic_eps', 'USD/shares', 'BASIC'),
    'EarningsPerShareDiluted': ('diluted_eps', 'USD/shares', 'DILUTED'),
    'WeightedAverageNumberOfSharesOutstandingBasic': ('weighted_average_basic_shares', 'shares', 'BASIC'),
    'WeightedAverageNumberOfDilutedSharesOutstanding': ('weighted_average_diluted_shares', 'shares', 'DILUTED'),
}
METRICS = frozenset(spec[0] for spec in SPECS.values())


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _period(item):
    """Identify reported months/weeks without assuming a December fiscal year."""
    try:
        start, end = (date.fromisoformat(item[k]) for k in ('start', 'end'))
        days = (end - start).days + 1
        fp, form = item['fp'], item['form']
        if form in ('10-Q/A', '10-K/A'):
            form = form.removesuffix('/A')
        if fp not in ('Q1', 'Q2', 'Q3', 'FY') or form not in ('10-Q', '10-K'):
            return None
        if (form == '10-K') != (fp == 'FY'):
            return None
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        if (start.day == 1 and end.day == monthrange(end.year, end.month)[1]
                and months in (3, 6, 9, 12)):
            length, calendar = months, 'CALENDAR_MONTHS'
        elif days in (91, 98, 182, 189, 273, 280, 364, 371):
            length = {91: 3, 98: 3, 182: 6, 189: 6, 273: 9, 280: 9, 364: 12, 371: 12}[days]
            calendar = 'REPORTED_FISCAL_WEEKS'
        else:
            return None
        expected = {'Q1': 3, 'Q2': 6, 'Q3': 9, 'FY': 12}[fp]
        if length not in ({expected} if fp == 'FY' else {3, expected}):
            return None
        role = ('full_year' if length == 12 else 'reported_quarter_duration' if length == 3
                else 'year_to_date_cumulative')
        return dict(period_role=role, period_start=start.isoformat(), period_end=end.isoformat(),
                    duration_days=days, reporting_calendar=calendar, fiscal_months=length)
    except (KeyError, TypeError, ValueError):
        return None


def comparable_periods(current, prior):
    """Exact month columns or whole fiscal weeks from the same filing only.

    A 13/14-week difference is disclosed, never turned into normalized growth.
    The caller separately owns filing identity, occurrence and share-basis checks.
    """
    a, b = _period(current), _period(prior)
    if not a or not b or any(a[k] != b[k] for k in ('period_role', 'reporting_calendar', 'fiscal_months')):
        return None
    cs, ce = (date.fromisoformat(a[k]) for k in ('period_start', 'period_end'))
    ps, pe = (date.fromisoformat(b[k]) for k in ('period_start', 'period_end'))
    if not ps < pe < cs < ce:
        return None
    if a['reporting_calendar'] == 'CALENDAR_MONTHS':
        def year_before(day):
            return day.replace(year=day.year - 1, day=min(day.day, monthrange(day.year - 1, day.month)[1]))
        if (ps, pe) != (year_before(cs), year_before(ce)):
            return None
        cautions = []
        if a['duration_days'] != b['duration_days']:
            cautions = ['CALENDAR_DAY_COUNT_DIFFERENCE']
    else:
        if (cs - ps).days not in (364, 371) or (ce - pe).days not in (364, 371):
            return None
        cautions = ['FISCAL_WEEK_COUNT_DIFFERENCE'] if a['duration_days'] != b['duration_days'] else []
    return dict(current=a, prior=b, cautions=cautions,
                basis='SAME_FILING_SAME_REPORTED_PERIOD', normalized_growth_eligible=False)


def _occurrence_errors(item, filing, unit, expected_unit):
    errors = []
    if (item.get('accn') != filing['accessionNumber'] or item.get('filed') != filing['filingDate']
            or item.get('form') != filing['form'] or not isinstance(item.get('fy'), int)
            or isinstance(item.get('fy'), bool) or not _period(item)):
        errors.append('PER_SHARE_FILING_OR_PERIOD_UNRESOLVED')
    if unit != expected_unit:
        errors.append('PER_SHARE_UNIT_MISMATCH')
    if not _finite(item.get('val')) or (expected_unit == 'shares' and item['val'] <= 0):
        errors.append('PER_SHARE_INVALID_VALUE')
    if any(item.get(k) for k in ('dimensions', 'segment', 'scenario', 'share_class')):
        errors.append('PER_SHARE_ENTITY_WIDE_SCOPE_UNPROVEN')
    return errors


def project_fields(plan, filing, payload, raw_sha, *, field_builder, projection_sha256=None):
    """Called only after the bounded SEC raw receipt and selected filing are verified."""
    fields, denied = [], []
    for concept, (metric, unit, basis) in SPECS.items():
        units = payload.get('facts', {}).get('us-gaap', {}).get(concept, {}).get('units', {})
        groups = {}
        for actual_unit, items in units.items():
            for ordinal, item in enumerate(items):
                if item.get('accn') == filing['accessionNumber']:
                    groups.setdefault((item.get('start'), item.get('end'), actual_unit), []).append((ordinal, item))
        current_groups = [(key, rows) for key, rows in groups.items() if key[1] == filing['reportDate']]
        if not current_groups:
            denied.append(dict(metric=metric, reason='PER_SHARE_CURRENT_OCCURRENCE_ABSENT'))
        for (start, end, actual_unit), candidates in current_groups:
            if len(candidates) != 1:
                denied.append(dict(metric=metric, reason='PER_SHARE_AMBIGUOUS_CURRENT_OCCURRENCE', period=[start, end]))
                continue
            ordinal, current = candidates[0]
            errors = _occurrence_errors(current, filing, actual_unit, unit)
            if errors:
                denied.append(dict(metric=metric, reason='PER_SHARE_CURRENT_NOT_ELIGIBLE', period=[start, end], details=errors))
                # Keep an explicit rejected occurrence for the existing offline
                # audit API. It never reaches the stock's eligible field list.
                lineage = dict(source_document_id=current.get('accn'), source_document_type=current.get('form'),
                    filing_date=current.get('filed'),
                    occurrence_id=f'facts.us-gaap.{concept}.units.{actual_unit}[{ordinal}]',
                    semantic='us-gaap:' + concept, period_start=start, period_end=end,
                    period_role=(_period(current) or {}).get('period_role', 'reported_duration'),
                    period_kind='duration', statement_basis='sec_companyfacts_entity_wide',
                    currency='USD' if actual_unit == 'USD/shares' else None if actual_unit == 'shares' else actual_unit,
                    unit=actual_unit, unit_scale=1, exact_source_occurrence=deepcopy(current),
                    fiscal_year=current.get('fy'), fiscal_period=current.get('fp'),
                    consolidation_explicitly_proven=False, accounting_standard='US-GAAP')
                fields.append(field_builder(plan, metric=metric, value=current.get('val'), lineage=lineage,
                    quality=errors, raw_sha=raw_sha, role='current', monetary=actual_unit != 'shares'))
                continue
            prior_groups = [(key, rows) for key, rows in groups.items()
                            if key[2] == unit and comparable_periods(current, rows[0][1])]
            prior, prior_ordinal, comparison = None, None, None
            status = 'PRIOR_COMPARABLE_OCCURRENCE_ABSENT'
            if not prior_groups:
                for (_, prior_end, _), rows in groups.items():
                    try:
                        distance = (date.fromisoformat(end) - date.fromisoformat(prior_end)).days
                    except (TypeError, ValueError):
                        continue
                    if 330 <= distance <= 400:
                        status = 'PRIOR_REPORTED_PERIOD_OR_UNIT_NOT_COMPARABLE'
                        break
            if len(prior_groups) > 1 or any(len(rows) != 1 for _, rows in prior_groups):
                status = 'PRIOR_COMPARABLE_OCCURRENCE_AMBIGUOUS'
            elif prior_groups:
                prior_ordinal, candidate = prior_groups[0][1][0]
                problems = _occurrence_errors(candidate, filing, unit, unit)
                if any(candidate.get(k) != current.get(k) for k in ('fy', 'fp', 'form', 'filed', 'accn')):
                    problems.append('PER_SHARE_FISCAL_METADATA_MISMATCH')
                if problems:
                    status = 'PRIOR_COMPARABLE_OCCURRENCE_NOT_ELIGIBLE'
                else:
                    prior = candidate
                    comparison = comparable_periods(current, prior)
                    status = 'SAME_FILING_COMPARISON_AVAILABLE'
            if prior is None:
                denied.append(dict(metric=metric, reason=status, period=[start, end]))
            occurrences = [dict(role='current', ordinal=ordinal, occurrence=deepcopy(current))]
            if prior is not None:
                occurrences.append(dict(role='comparative', ordinal=prior_ordinal, occurrence=deepcopy(prior)))
            proof = dict(contract=CONTRACT, financial_plan_sha256=digest(plan),
                original_projection_sha256=projection_sha256, metric=metric, concept=concept,
                unit=unit, share_basis=basis, issuer=plan['issuer'], ticker=plan['ticker'],
                security=deepcopy(plan['security']), raw_artifact_sha256=raw_sha,
                filing={k: filing[k] for k in ('accessionNumber', 'filingDate', 'reportDate', 'form')},
                occurrences=occurrences, comparison_status=status, comparison=comparison,
                share_class_basis='SEC_ENTITY_WIDE_NOT_TRADED_CLASS_QUALIFIED',
                split_adjustment_basis='LATEST_FILING_AS_REPORTED_NO_CROSS_VINTAGE_ADJUSTMENT',
                valuation_denominator_eligible=False, direction_eligible=False)
            proof['receipt_sha256'] = digest(proof)
            for occurrence in occurrences:
                item = occurrence['occurrence']
                period = _period(item)
                lineage = dict(source_document_id=item['accn'], source_document_type=item['form'],
                    filing_date=item['filed'], occurrence_id=f'facts.us-gaap.{concept}.units.{unit}[{occurrence["ordinal"]}]',
                    semantic='us-gaap:' + concept, period_start=item['start'], period_end=item['end'],
                    period_role=period['period_role'], period_kind='duration',
                    statement_basis='sec_companyfacts_entity_wide', currency='USD' if unit == 'USD/shares' else None,
                    unit=unit, unit_scale=1, exact_source_occurrence=deepcopy(item),
                    fiscal_year=item['fy'], fiscal_period=item['fp'], accounting_standard='US-GAAP',
                    consolidation_explicitly_proven=False, share_basis=basis,
                    valuation_or_recurring_profit_eligible=False, valuation_denominator_eligible=False,
                    per_share_context=deepcopy(proof))
                fields.append(field_builder(plan, metric=metric, value=item['val'], lineage=lineage, quality=[],
                    raw_sha=raw_sha, role=occurrence['role'], monetary=unit == 'USD/shares'))
    return fields, denied


def verified_fields(view, stock):
    """Bind per-share context to its own current Source owner, not revenue periods."""
    projection, owner = view.get('projection') or {}, view.get('selected_financial_owner') or {}
    if (not projection or owner.get('owner_type') != 'direct_sec' or owner.get('bridge_receipt')
            or owner.get('monitored_security') != view.get('ticker')
            or owner.get('selected_projection_sha256') != digest(projection)):
        return []
    admitted = []
    for row in stock.get('reported_absolute_context_fields', ()):
        proof = row.get('per_share_context')
        try:
            if not isinstance(proof, dict) or proof.get('contract') != CONTRACT:
                continue
            if (proof['receipt_sha256'] != digest({k: v for k, v in proof.items() if k != 'receipt_sha256'})
                    or row['normalized_hash'] != digest({k: v for k, v in row.items() if k != 'normalized_hash'})
                    or proof['original_projection_sha256'] != digest(projection)
                    or proof['financial_plan_sha256'] != projection.get('plan_sha256')
                    or proof['issuer'] != owner.get('issuer_identity')
                    or proof['ticker'] != view['ticker'] or row['ticker'] != view['ticker']
                    or proof['security']['canonical_security_id'] != (view.get('valuation_view') or {}).get('security_id')
                    or row['canonical_security_id'] != proof['security']['canonical_security_id']
                    or row['canonical_company_id'] != proof['security']['canonical_company_id']
                    or row['source_provider'] != 'sec_edgar' or row['provider_issuer_id'] != proof['issuer']
                    or row.get('context_eligible') is not True or row.get('quality_errors')
                    or row.get('source_use') != 'ABSOLUTE_CONTEXT_ELIGIBLE'
                    or row.get('direction_eligible') is not False
                    or row.get('valuation_denominator_eligible') is not False
                    or row.get('valuation_or_recurring_profit_eligible') is not False
                    or proof.get('direction_eligible') is not False
                    or proof.get('valuation_denominator_eligible') is not False):
                continue
            metric, unit, basis = SPECS[proof['concept']]
            if ((row['metric'], row['unit'], row['share_basis']) != (metric, unit, basis)
                    or (proof['metric'], proof['unit'], proof['share_basis']) != (metric, unit, basis)
                    or row['semantic'] != 'us-gaap:' + proof['concept']
                    or row['currency'] != ('USD' if unit == 'USD/shares' else None)
                    or row['unit_scale'] != 1 or row['statement_basis'] != 'sec_companyfacts_entity_wide'
                    or row.get('period_kind') != 'duration'
                    or proof.get('share_class_basis') != 'SEC_ENTITY_WIDE_NOT_TRADED_CLASS_QUALIFIED'
                    or proof.get('split_adjustment_basis') != 'LATEST_FILING_AS_REPORTED_NO_CROSS_VINTAGE_ADJUSTMENT'
                    or row['raw_artifact_sha256'] != proof['raw_artifact_sha256']
                    or row['source_document_id'] != proof['filing']['accessionNumber']
                    or row['source_document_type'] != proof['filing']['form']
                    or row['filing_date'] != proof['filing']['filingDate']):
                continue
            occurrences = proof['occurrences']
            current = occurrences[0]['occurrence']
            if (occurrences[0]['role'] != 'current' or current['end'] != proof['filing']['reportDate']
                    or len(occurrences) not in (1, 2)):
                continue
            if len(occurrences) == 2:
                prior = occurrences[1]['occurrence']
                comparison = comparable_periods(current, prior)
                if (occurrences[1]['role'] != 'comparative' or comparison is None
                        or proof['comparison'] != comparison
                        or proof['comparison_status'] != 'SAME_FILING_COMPARISON_AVAILABLE'
                        or any(prior[k] != current[k] for k in ('fy', 'fp', 'form', 'filed', 'accn'))):
                    continue
            elif proof['comparison'] is not None or proof['comparison_status'] == 'SAME_FILING_COMPARISON_AVAILABLE':
                continue
            if any(_occurrence_errors(o['occurrence'], proof['filing'], unit, unit) for o in occurrences):
                continue
            candidates = [o for o in occurrences if o['role'] == row['current_prior_role']]
            if len(candidates) != 1:
                continue
            selected = candidates[0]
            source = selected['occurrence']
            if (row['exact_source_occurrence'] != source or row['value'] != source['val']
                    or row['occurrence_id'] != f'facts.us-gaap.{proof["concept"]}.units.{unit}[{selected["ordinal"]}]'
                    or row['period_start'] != source['start'] or row['period_end'] != source['end']
                    or row['period_role'] != _period(source)['period_role']):
                continue
            admitted.append(row)
        except (KeyError, TypeError, ValueError, IndexError):
            # Optional evidence fails at its own boundary, not the full market.
            continue
    return admitted


def verified_limits(view, stock):
    """Explain source rejection without calling an existing value uncollected."""
    limits = stock.get('reported_per_share_context_limits') or {}
    owner, projection = view.get('selected_financial_owner') or {}, view.get('projection') or {}
    if (limits.get('contract') != CONTRACT or owner.get('owner_type') != 'direct_sec'
            or owner.get('bridge_receipt') or owner.get('monitored_security') != view.get('ticker')
            or owner.get('selected_projection_sha256') != digest(projection)
            or limits.get('original_projection_sha256') != digest(projection)
            or limits.get('financial_plan_sha256') != projection.get('plan_sha256')
            or limits.get('ticker') != view.get('ticker') or limits.get('issuer') != owner.get('issuer_identity')
            or limits.get('receipt_sha256') != digest({k: v for k, v in limits.items() if k != 'receipt_sha256'})):
        return []
    return deepcopy(limits.get('denied', []))
