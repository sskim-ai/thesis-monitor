"""Compact matched business context for fresh price-expectation judgments.

The canonical economic-context owner has already selected and bound these
observations. This is a deterministic guide to those same refs, not another
source, directional proposition, independent valuation, or stance gate.
"""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from math import isfinite

from app.services.dart_financial_sector import has_financial_sector_context
from app.services.new_buyer_base_contract import number

VERSION = 'price-expectation-business-context-v1'
PROMPT_SUFFIX = '-price-expectation-business-context-v1'
FIELD = 'price_expectation_business_context'
SCOPE = 'REPORTED_COMPARISON_CONTEXT_ONLY_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'
_GROUPS = {
    'revenue': 'OPERATING_ENGINE', 'operating_income': 'OPERATING_ENGINE',
    'bank_net_revenue': 'OPERATING_ENGINE', 'operating_margin': 'OPERATING_ENGINE',
    'income_before_tax': 'REPORTED_EARNINGS',
    'continuing_operations_before_tax': 'REPORTED_EARNINGS',
    'net_income': 'REPORTED_EARNINGS', 'owners_parent_net_income': 'REPORTED_EARNINGS',
    'common_net_income': 'REPORTED_EARNINGS', 'basic_eps': 'PER_SHARE',
    'diluted_eps': 'PER_SHARE', 'operating_cash_flow': 'CASH_GENERATION',
    'operating_cashflow': 'CASH_GENERATION',
}
_FACETS = {
    'OPERATING_ENGINE': ('PROFIT_ENGINE', 'GROWTH_AND_CYCLE'),
    'REPORTED_EARNINGS': ('EARNINGS_QUALITY',),
    'PER_SHARE': ('PER_SHARE',),
    'CASH_GENERATION': ('CASH_AND_CAPITAL',),
}
_INSURANCE_METRICS = frozenset(('insurance_service_result',))
_DART_EARNINGS_VERSION = 'DART_REPORTED_EARNINGS_CONTEXT_V1'


def _number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)
    except (TypeError, OverflowError):
        return False


def _same_fields(a, b, fields):
    return all(a.get(k) is not None and a[k] != '' and type(a[k]) is type(b.get(k))
               and a[k] == b[k] for k in fields)


def _valid_dates(current, prior):
    try:
        a, b = (tuple(date.fromisoformat(v) for v in p) for p in (current, prior))
        return b[0] < b[1] < a[0] < a[1]
    except (TypeError, ValueError):
        return False


def _calendar_year_pair(current, prior):
    if not _valid_dates(current, prior):
        return False
    a, b = (tuple(date.fromisoformat(v) for v in p) for p in (current, prior))
    return b == tuple(v.replace(year=v.year-1, day=min(v.day, monthrange(v.year-1, v.month)[1]))
                      for v in a)


def _period(v):
    return [v.get('period_start'), v.get('period_end')]


def _change(a, b):
    return 'HIGHER' if a > b else 'LOWER' if a < b else 'UNCHANGED'


def _row(metric, refs, current, prior, unit, current_period, prior_period, kind,
         *, period_role, caution=()):
    if metric not in _GROUPS or not (_number(current) and _number(prior) and unit):
        return None
    if not _valid_dates(current_period, prior_period):
        return None
    return dict(metric=metric, source_refs=list(refs), source_comparison_kind=kind,
                current_value=current, prior_value=prior, unit=unit,
                current_period=current_period, prior_period=prior_period, period_role=period_role,
                observed_change=_change(current, prior), comparison_cautions=list(caution))


def _canonical(row):
    v = row['observation']
    keys = ('metric', 'issuer_id', 'source_ticker', 'source_receipt', 'currency',
            'statement_basis', 'period_type')
    if not (row.get('kind') == 'REPORTED_COMPARISON'
            and row['ref_id'].startswith('canonical:earnings_comparison:')
            and all(v.get(k) for k in keys) and v['metric'] in _GROUPS):
        return None
    return _row(v['metric'], [row['ref_id']], v.get('current_value'),
                v.get('prior_comparable_value'), v['currency'], _period(v),
                [v.get('prior_period_start'), v.get('prior_period_end')], row['kind'],
                period_role=v['period_type'], caution=v.get('anomaly_cautions', ()))


def _pair_by_ref(rel, index):
    refs = rel.get('source_refs')
    if not (isinstance(refs, list) and len(refs) == 2 and len(set(refs)) == 2
            and set(refs) <= index.keys()):
        return None
    return [index[r] for r in refs]


def _reported_relationship(rel, index, financial):
    pair = _pair_by_ref(rel, index)
    if pair is None:
        return None
    a, b = (r['observation'] for r in pair)
    kind, metric = rel.get('kind'), rel.get('metric')
    refs = rel['source_refs']
    if kind == 'OPERATING_MARGIN_COMPARISON':
        if financial or rel.get('scope') != 'DERIVED_CONTEXT_NOT_INDEPENDENT_DIRECTION':
            return None
        if (any(r.get('kind') != 'REPORTED_COMPARISON' or not _canonical(r) for r in pair)
                or (a.get('metric'), b.get('metric')) != ('revenue', 'operating_income')
                or not _same_fields(a, b, ('issuer_id', 'source_ticker', 'source_receipt', 'currency',
                    'statement_basis', 'period_type', 'period_start', 'period_end',
                    'prior_period_start', 'prior_period_end'))
                or min(a['current_value'], a['prior_comparable_value']) <= 0):
            return None
        # The existing owner built the relation. Verify exact operands, not a
        # new margin or vote. The cash/per-share contexts keep other clocks.
        if (rel.get('current_pct') != float(number(b['current_value']) / number(a['current_value']) * 100)
                or rel.get('prior_pct') != float(number(b['prior_comparable_value']) / number(a['prior_comparable_value']) * 100)):
            return None
        return _row('operating_margin', refs, rel['current_pct'], rel['prior_pct'], '%',
                    _period(a), [a['prior_period_start'], a['prior_period_end']], kind,
                    period_role=a['period_type'])
    if metric not in _GROUPS or a.get('metric') != metric or b.get('metric') != metric:
        return None
    if not _same_fields(a, b, ('metric', 'currency', 'unit', 'semantic', 'statement_basis',
                              'source_document_id', 'source_provider', 'period_role')):
        return None
    if not (_number(a.get('value')) and _number(b.get('value'))):
        return None
    if kind == 'REPORTED_CASH_FLOW_SAME_FISCAL_PERIOD':
        if (financial or metric != 'operating_cash_flow'
                or rel.get('scope') != 'CONTEXT_ONLY_NO_INDEPENDENT_DIRECTION_OR_VALUATION'
                or rel.get('change') != a['value'] - b['value']
                or rel.get('unit') != a['unit'] or rel.get('currency') != a['currency']
                or not _same_fields(a, b, ('provider_issuer_id',))
                or any(r.get('kind') != 'REPORTED_ABSOLUTE_CONTEXT_ONLY' for r in pair)
                or any(v.get('reported_value_basis') != 'DOCUMENT_XML_CFS_RECONCILED'
                       or v.get('valuation_or_recurring_profit_eligible') is not False
                       or v.get('issuer_scope') for v in (a, b))
                or (a.get('current_prior_role'), b.get('current_prior_role')) != ('current', 'prior')
                or not _calendar_year_pair(_period(a), _period(b))):
            return None
        return _row(metric, refs, a['value'], b['value'], a['unit'], _period(a),
                    _period(b), kind, period_role=a['period_role'])
    if kind not in ('REPORTED_DURATION_COMPARISON_CONTEXT_ONLY',
                    'REPORTED_PER_SHARE_COMPARISON_CONTEXT_ONLY'):
        return None
    if (rel.get('scope') != 'SAME_FILING_CONTEXT_NOT_INDEPENDENT_DIRECTION_OR_VALUATION'
            or rel.get('basis') != 'SAME_FILING_SAME_REPORTED_PERIOD'
            or (a.get('current_prior_role'), b.get('current_prior_role')) != ('current', 'comparative')
            or rel.get('current_value') != a['value'] or rel.get('prior_value') != b['value']
            or rel.get('unit') != a['unit']):
        return None
    if kind == 'REPORTED_DURATION_COMPARISON_CONTEXT_ONLY':
        proof = b.get('reported_duration_comparison') or {}
        if (proof.get('current_ref') != refs[0]
                or proof.get('direction_eligible') is not False
                or proof.get('valuation_denominator_eligible') is not False):
            return None
    else:
        proof = a.get('reported_per_share_context') or {}
        prior = b.get('reported_per_share_context') or {}
        if (not proof.get('receipt_sha256') or proof['receipt_sha256'] != prior.get('receipt_sha256')
                or proof.get('comparison_status') != 'SAME_FILING_COMPARISON_AVAILABLE'
                or not _same_fields(a, b, ('share_basis',))
                or rel.get('share_basis') != a['share_basis']):
            return None
    comparison = proof.get('comparison') or {}
    if not all(k in comparison and comparison[k] == rel.get(k)
               for k in ('current', 'prior', 'basis', 'cautions')):
        return None
    if (_period(comparison['current']) != _period(a)
            or _period(comparison['prior']) != _period(b)):
        return None
    if financial and _GROUPS[metric] == 'CASH_GENERATION':
        return None
    return _row(metric, refs, a['value'], b['value'], a['unit'], _period(a), _period(b),
                kind, period_role=a['period_role'], caution=comparison['cautions'])


def _same_filing_pairs(index):
    """DART-selected same-report components and official issuer EPS context.

    Absolute current/prior amounts from different filing vintages are not
    pairs; the independent period, method and owner fields must agree.
    """
    grouped = defaultdict(lambda: defaultdict(list))
    for r in index.values():
        v, kind = r['observation'], r.get('kind')
        metric = v.get('metric')
        if (kind == 'REPORTED_OPERATING_CONTEXT_ONLY' and metric in _GROUPS
                and _GROUPS[metric] == 'REPORTED_EARNINGS'
                and v.get('selection_version') == _DART_EARNINGS_VERSION):
            fields = ('metric', 'source_document_id', 'filing_date', 'semantic', 'statement_basis',
                      'currency', 'unit', 'period_role')
            role, period_role = v.get('current_prior_role'), v.get('period_role')
        elif (kind == 'REPORTED_EPS_CONTEXT_ONLY' and metric in ('basic_eps', 'diluted_eps')
                and v.get('subject_class') == 'ORDINARY' and v.get('statement_basis') == 'CFS'
                and v.get('profit_scope') == 'TOTAL' and v.get('unit') == 'KRW/shares'
                and v.get('currency') == 'KRW' and v.get('occurrence_id') == r['ref_id']
                and not v.get('current_vintage_annual_reference')):
            fields = ('metric', 'accession', 'publication_date', 'xml_sha256', 'subject_class',
                      'statement_basis', 'profit_scope', 'currency', 'unit', 'period_type')
            role, period_role = v.get('role'), v.get('period_type')
        else:
            continue
        if (role not in ('current', 'prior') or not all(v.get(f) for f in fields)
                or not _number(v.get('value'))):
            continue
        grouped[(kind, period_role, *[v[f] for f in fields])][role].append(r)
    for (kind, period_role, *_), roles in grouped.items():
        if set(roles) != {'current', 'prior'} or any(len(x) != 1 for x in roles.values()):
            continue
        a, b = roles['current'][0], roles['prior'][0]
        x, y = (r['observation'] for r in (a,b))
        if not _calendar_year_pair(_period(x), _period(y)):
            continue
        yield _row(x['metric'], [a['ref_id'], b['ref_id']], x['value'], y['value'],
                    x['unit'], _period(x), _period(y), kind, period_role=period_role)


def build_business_counterpoints(economic_context):
    """Build without altering Source, facets, eligible claim sets or old schemas."""
    seen = defaultdict(list)
    for r in economic_context.get('observations', ()):
        if (isinstance(r, dict) and isinstance(r.get('ref_id'), str) and r['ref_id']
                and isinstance(r.get('observation'), dict)):
            seen[r['ref_id']].append(r)
    # A duplicate ref is ambiguous rather than authority to select a row.
    index = {k: v[0] for k, v in seen.items() if len(v) == 1}
    financial = (has_financial_sector_context(index.values())
                 or any(r['observation'].get('metric') in _INSURANCE_METRICS for r in index.values()))
    rows = [_canonical(r) for r in index.values()]
    rows += [_reported_relationship(r, index, financial)
             for r in economic_context.get('relationships', ()) if isinstance(r, dict)]
    rows += list(_same_filing_pairs(index))
    grouped = defaultdict(list)
    by_metric_period = defaultdict(list)
    for item in rows:
        if item is None or (financial and _GROUPS[item['metric']] == 'CASH_GENERATION'):
            continue
        key = (item['metric'], tuple(item['current_period']), tuple(item['prior_period']))
        if item not in by_metric_period[key]:
            by_metric_period[key].append(item)
    for values in by_metric_period.values():
        # A conflicting re-description of the same pair is not an extra vote.
        if len(values) != 1:
            continue
        item = values[0]
        grouped[_GROUPS[item['metric']]].append(item)

    assessment = economic_context.get('business_assessment') or {}
    facets = assessment.get('facets', ())
    if isinstance(facets, dict):
        facets = [dict(facet=k, **v) for k,v in facets.items()]
    groups = []
    for group, items in sorted(grouped.items()):
        changes = {r['observed_change'] for r in items}
        signal = ('MIXED_REPORTED_MOVEMENTS' if {'HIGHER', 'LOWER'} <= changes
                  else 'REPORTED_LOWER' if 'LOWER' in changes
                  else 'REPORTED_HIGHER' if 'HIGHER' in changes else 'UNCHANGED')
        facet_refs = {r for f in facets if f.get('facet') in _FACETS[group]
                      for r in f.get('evidence_refs', ()) if r in index}
        groups.append(dict(group=group, observed_changes=signal,
            rows=sorted(items, key=lambda r:(r['metric'], r['current_period'], r['source_refs'])),
            accepted_facet_refs=sorted(facet_refs)))
    all_changes = {r['observed_change'] for g in groups for r in g['rows']}
    pattern = ('MIXED_REPORTED_CONTEXT' if {'HIGHER', 'LOWER'} <= all_changes
               else 'LOWER_REPORTED_CONTEXT' if 'LOWER' in all_changes
               else 'NO_MATCHED_LOWER_OBSERVATION_IN_INDEX' if groups else 'NO_MATCHED_CONTEXT')
    return dict(version=VERSION, scope=SCOPE, comparison_groups=groups,
                observed_pattern=pattern, financial_cash_interpretation_excluded=financial)
