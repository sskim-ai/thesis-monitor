"""Price-blind, context-only arithmetic over already-owned CORE observations.

No new facts, evidence identities, methods, price inputs or direction authority.
The source owner still decides availability and the response schema is unchanged.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import math
import re

VERSION = 'BUSINESS_VALUATION_BASIS_V1'
MAX_BYTES = 3072
PROMPT = """Where valuation_assumptions.basis_review is present, start with the actual
same-scope reported ratios and eligible denominator: explain why profit level
or book is a defensible base before testing the multiple. Resolve the most
material downside with a traceable low/base/high model assumption if supported:
which observed ratio bounds the earnings change, and which separate persistence,
funding or return mechanism justifies the multiple? Do not count the same risk
twice. The ratios are context-only arithmetic, not forecast, normalized profit,
sustainable ROE or evidence IDs. Cite original source-business refs in the
existing fields. No missing ratio is a prerequisite; decline with the decisive
unbounded assumption if needed. No quotes, invented rates, historical valuation
series or arbitrary defaults. A conditional proposal is optional."""


CAPITAL_COST_GUIDANCE = """capital_cost_context is a dated MARKET-owner reference
for valuation assumptions only, not a new business fact, direction/tier vote,
company borrowing cost, equity hurdle or required spread. The dated government
yield and rated corporate yield are different instruments. Do not mechanically
equate any of them to required equity return. Distinguish the assumed incremental
equity-risk compensation, growth, payout or durable return on capital from the
observed rates. If support for their magnitude is absent, decline that mechanism
or use defensible BUSINESS_JUDGMENT; do not import a peer multiple or rate, or
require future realization of a bounded scenario. Cite owned business evidence
in the existing fields, not market context keys. No proposal quota applies."""


# Explicit provider-owned financial account roles; no segments, per-share rows,
# securities data, prompt-supplied values, or text extraction.
_METRICS = {
    'revenue', 'operating_income', 'gross_profit', 'net_income',
    'owners_parent_net_income', 'finance_costs', 'interest_expense_nonoperating',
    'operating_cash_flow', 'operating_cashflow', 'cash_flow_net_income',
    'ppe_capex_cash_outflow', 'intangible_cash_acquisition', 'assets', 'liabilities',
    'cash_and_cash_equivalents', 'debt_including_current', 'equity',
    'stockholders_equity',
    # Exact optional SEC context; never synthesize net/total borrowing or cash.
    'dividends_payable_current', 'long_term_debt_current', 'long_term_debt_noncurrent',
    'current_assets', 'current_liabilities', 'interest_expense',
}
_PERIODS = {
    'single_quarter': 'quarter', 'SINGLE_QUARTER': 'quarter',
    'reported_quarter_duration': 'quarter',
    'year_to_date_cumulative': 'YTD', 'point_in_time': 'instant',
}
_SCOPES = {'consolidated', 'sec_companyfacts_entity_wide'}
_CURRENCIES = {'KRW', 'USD', 'TWD', 'CNY'}


def _decimal(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        answer = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return None
    if not answer.is_finite():
        return None
    magnitude = answer.copy_abs()
    return answer if magnitude == 0 or Decimal('1e-12') <= magnitude <= Decimal('1e30') else None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def capital_cost_context(market_context, *, assessment_date, market):
    """Use only dated, already-published nominal yields in the MARKET owner view.

    No quote, new evidence ID, new request, synthesized yield or equity hurdle.
    The observed date and publication qualifier are copied, never refreshed.
    """
    if not isinstance(market_context, dict) or not isinstance(market, str):
        return None
    market = market.upper()
    fields = {
        'US': (('DGS10', 'fred', 'USD'),),
        'KR': (('KR_GOVT_3Y', 'ecos', 'KRW'),
               ('KR_CORP_3Y_AA_MINUS', 'ecos', 'KRW')),
    }.get(market)
    cutoff = _day(assessment_date)
    if (fields is None or cutoff is None
            or market_context.get('market') != market
            or market_context.get('assessment_date') != assessment_date):
        return None
    session = market_context.get('session_context')
    if not isinstance(session, dict):
        return None
    completed = _day(session.get('latest_completed_regular_session_date'))
    macro = market_context.get('macro_context')
    if completed is None or completed > cutoff or not isinstance(macro, dict):
        return None
    rows = []
    for series, provider, currency in fields:
        row = macro.get('market:nominal_yield:' + series)
        if (not isinstance(row, dict) or row.get('series_code') != series
                or row.get('provider') != provider
                or row.get('scope') != 'DATED_FINANCIAL_CONDITIONS_NOT_SESSION_DIRECTION'
                or row.get('publication_state') not in
                    ('LATEST_PUBLISHED_VERIFIED', 'CURRENT_SESSION_OR_DATE')):
            continue
        day = _day(row.get('observation_date'))
        values = row.get('values')
        level = values.get('level_pct') if isinstance(values, dict) else None
        if (day is None or day > completed or not isinstance(level, dict)
                or level.get('unit') != 'pct'
                or type(level.get('value')) not in (int, float)
                or _decimal(level['value']) is None):
            continue
        rows.append(dict(series=series, provider=provider, currency=currency,
                         observation_date=row['observation_date'],
                         publication_state=row['publication_state'],
                         level_pct=level['value']))
    if not rows:
        return None
    return dict(scope='VALUATION_CONTEXT_ONLY', rows=rows)


def _rounded(value):
    try:
        answer = float(value)
    except (ValueError, OverflowError):
        return None
    return round(answer, 2) if math.isfinite(answer) else None


def _pct(a, b):
    # A negative or zero denominator has no economically meaningful ratio.
    return _rounded(a / b * 100) if b > 0 else None


def _records(descriptions, *, include_invalid_comparison_operands=False):
    """Use only the original full rows carried by the existing alias owner."""
    for description in descriptions:
        row = description.get('observation')
        ref = description.get('ref_id')
        if (description.get('role') != 'BUSINESS_CONTEXT' or not isinstance(row, dict)
                or not isinstance(ref, str) or not ref.startswith('source-business:')
                or description.get('source_refs') != [row.get('ref_id')]):
            continue
        x = row.get('observation')
        if not isinstance(x, dict):
            continue
        metric, currency, basis = x.get('metric'), x.get('currency'), x.get('statement_basis')
        if metric not in _METRICS or currency not in _CURRENCIES or basis not in _SCOPES:
            continue
        metric = 'operating_cashflow' if metric == 'operating_cash_flow' else metric
        kind = row.get('kind')
        entries = []
        if kind == 'REPORTED_COMPARISON':
            if metric not in ('revenue', 'operating_income'):
                continue
            doc, role = x.get('source_receipt'), _PERIODS.get(x.get('period_type'))
            entries = [('current', x.get('period_start'), x.get('period_end'), x.get('current_value')),
                       ('prior', x.get('prior_period_start'), x.get('prior_period_end'), x.get('prior_comparable_value'))]
        elif kind in ('REPORTED_OPERATING_CONTEXT_ONLY', 'REPORTED_ABSOLUTE_CONTEXT_ONLY'):
            if x.get('unit') != currency:
                continue
            if (x.get('formal_state') not in (None, 'FORMAL')
                    or not isinstance(x.get('semantic'), str)
                    or not x['semantic']):
                continue
            doc, role = x.get('source_document_id'), _PERIODS.get(x.get('period_role'))
            if x.get('period_kind') not in (None, 'instant' if role == 'instant' else 'duration'):
                continue
            current_prior = x.get('current_prior_role')
            if current_prior == 'comparative':
                current_prior = 'prior'
            entries = [(current_prior, x.get('period_start'), x.get('period_end'), x.get('value'))]
        else:
            continue
        if not isinstance(doc, str) or not doc or role is None:
            continue
        for position, start, end, raw in entries:
            value = _decimal(raw)
            a, b = _day(start), _day(end)
            if (position not in ('current', 'prior') or a is None or b is None
                    or a > b or (role == 'instant') != (a == b)):
                continue
            if value is None and not (include_invalid_comparison_operands
                                      and kind == 'REPORTED_COMPARISON'):
                continue
            # A duration's canonical dates are literal; no annualization.
            yield ((doc, currency, basis, role, start, end, position),
                   metric, value, ref)


def _records_by_scope(descriptions):
    records = defaultdict(lambda: defaultdict(list))
    for scope, metric, value, ref in _records(descriptions):
        records[scope][metric].append((value, ref))
    cleaned = {}
    for scope, metrics in records.items():
        # Conflicting same-scope duplicates disable that operand. Same-value
        # duplicates are still distinct source accounts: do not arbitrate them.
        cleaned[scope] = {m: rows[0] for m, items in metrics.items()
                          if len(rows := list(set(items))) == 1}
    return cleaned


def _prior_key(current):
    doc, currency, basis, role, start, end, position = current
    if position != 'current' or role == 'instant':
        return None
    a, b = _day(start), _day(end)
    try:
        return (doc, currency, basis, role, a.replace(year=a.year - 1).isoformat(),
                b.replace(year=b.year - 1).isoformat(), 'prior')
    except ValueError:  # no leap-day normalization
        return None


def _sec_reported_priors(descriptions, records):
    """Exact SEC owner comparison pairs, not inferred fiscal-date offsets."""
    priors = defaultdict(set)
    conflicts = set()
    for description in descriptions:
        row = description.get('observation')
        if not isinstance(row, dict) or row.get('kind') != 'REPORTED_COMPARISON':
            continue
        # Keep a declared, date-qualified comparison visible even when one
        # numeric operand is missing. _records_by_scope never accepts that
        # operand; the join below must treat the incomplete pair as a conflict.
        items = list(_records([description], include_invalid_comparison_operands=True))
        current = [item for item in items if item[0][-1] == 'current'
                   and item[0][2] == 'sec_companyfacts_entity_wide']
        if len(current) != 1:
            continue
        scope, metric, value, ref = current[0]
        prior = [item for item in items if item[0][-1] == 'prior']
        if len(prior) != 1:
            conflicts.add(scope)
            continue
        previous, pm, pv, pr = prior[0]
        if (value is None or pv is None or scope[:4] != previous[:4] or metric != pm or ref != pr
                or records.get(scope, {}).get(metric) != (value, ref)
                or records.get(previous, {}).get(metric) != (pv, pr)):
            conflicts.add(scope)
            continue
        priors[scope].add(previous)
    # A conflicting or incomplete owner pair cannot be rescued by another
    # metric's dates or by nearest-calendar matching.
    conflicts.update(scope for scope, choices in priors.items() if len(choices) != 1)
    return {scope: next(iter(choices)) for scope, choices in priors.items()
            if scope not in conflicts}, conflicts


def _equal_week_fiscal_pair(scope, previous):
    # Restrict the extension to an already owner-linked duration whose
    # endpoints are shifted by exactly 52 or 53 weeks. No new period pairing,
    # annualization, leap-day normalization or unequal-duration inference.
    if (scope[:4] != previous[:4] or scope[3] not in ('quarter', 'YTD')
            or scope[-1] != 'current' or previous[-1] != 'prior'):
        return False
    a, b, pa, pb = map(_day, (*scope[4:6], *previous[4:6]))
    return (None not in (a, b, pa, pb) and pa <= pb < a <= b
            and (a - pa).days == (b - pb).days in (364, 371))


# A ratio name explicitly states the arithmetic, e.g. finance costs are
# not necessarily interest expense; PPE payments are not all capex or FCF.
_RATIOS = (
    ('gross_profit_to_revenue_pct', 'gross_profit', 'revenue', ('quarter', 'YTD')),
    ('operating_income_to_revenue_pct', 'operating_income', 'revenue', ('quarter', 'YTD')),
    ('owners_parent_income_to_revenue_pct', 'owners_parent_net_income', 'revenue', ('quarter', 'YTD')),
    ('finance_costs_to_operating_income_pct', 'finance_costs', 'operating_income', ('quarter', 'YTD')),
    ('interest_to_operating_income_pct', 'interest_expense_nonoperating', 'operating_income', ('quarter', 'YTD')),
    ('ocf_to_total_net_income_pct', 'operating_cashflow', 'net_income', ('quarter', 'YTD')),
    ('ocf_to_cash_flow_net_income_pct', 'operating_cashflow', 'cash_flow_net_income', ('quarter', 'YTD')),
    ('ppe_cash_payment_to_ocf_pct', 'ppe_capex_cash_outflow', 'operating_cashflow', ('quarter', 'YTD')),
    ('intangible_cash_payment_to_ocf_pct', 'intangible_cash_acquisition', 'operating_cashflow', ('quarter', 'YTD')),
    ('liabilities_to_assets_pct', 'liabilities', 'assets', ('instant',)),
    ('cash_to_liabilities_pct', 'cash_and_cash_equivalents', 'liabilities', ('instant',)),
    ('debt_to_assets_pct', 'debt_including_current', 'assets', ('instant',)),
)
_NONNEG = {'finance_costs', 'interest_expense_nonoperating', 'ppe_capex_cash_outflow',
           'intangible_cash_acquisition', 'assets', 'liabilities', 'cash_and_cash_equivalents',
           'debt_including_current'}


_FINANCIAL_INDUSTRIAL_RATIOS = {
    'ocf_to_total_net_income_pct', 'ocf_to_cash_flow_net_income_pct',
    'ppe_cash_payment_to_ocf_pct', 'intangible_cash_payment_to_ocf_pct',
    'interest_to_operating_income_pct', 'finance_costs_to_operating_income_pct',
    'reported_interest_expense_to_operating_income_pct',
}


def _group(current, prior, scope, prior_scope, existing_growth, *, financial=False):
    doc, currency, basis, role, start, end, _ = scope
    result = dict(document=doc, currency=currency, statement_basis=basis, period_role=role,
                  period=[start, end], ratios={}, operand_refs={})
    # Prior period is same-filing and same role, either the original
    # calendar match or an explicit owner-linked equal-week fiscal duration.
    if prior:
        result['prior_period'] = list(prior_scope[4:6])
    for name, a, b, roles in _RATIOS:
        if financial and name in _FINANCIAL_INDUSTRIAL_RATIOS:
            continue
        if role not in roles or a not in current or b not in current:
            continue
        av, ar = current[a]
        bv, br = current[b]
        if a in _NONNEG and av < 0:
            continue
        c = _pct(av, bv)
        if c is None:
            continue
        values = [c]
        refs = {a: [ar], b: [br]}
        if prior and a in prior and b in prior:
            pav, par = prior[a]
            pbv, pbr = prior[b]
            p = None if a in _NONNEG and pav < 0 else _pct(pav, pbv)
            if p is not None:
                values.append(p)
                refs[a].append(par)
                refs[b].append(pbr)
        result['ratios'][name] = values
        # Lists of current, then prior refs; shared operands are stored once.
        for metric, owned in refs.items():
            previous = result['operand_refs'].get(metric, [])
            if len(owned) > len(previous):
                result['operand_refs'][metric] = owned
    if role != 'instant':
        for metric in ('revenue', 'operating_income'):
            if metric not in current or metric not in prior:
                continue
            cv, cr = current[metric]
            pv, pr = prior[metric]
            reported = existing_growth.get(cr)
            # Do not infer a comparison where the source owner omitted
            # growth_pct (e.g. negative earnings or unsuitable fiscal periods).
            # The exact same comparison row must own both operands.
            if cv < 0 or pv <= 0 or cr != pr or reported is None:
                continue
            calculated = _pct(cv - pv, pv)
            if calculated is not None and abs(Decimal(str(calculated)) - reported) <= Decimal('0.01'):
                result['ratios'][metric + '_reported_change_pct'] = [calculated]
                result['operand_refs'][metric] = [cr, pr]
    return result if result['ratios'] else None


def _bytes(value):
    # Use the same escaping behavior as the canonical input serializer, but
    # bound the new block independently of the already-existing request budget.
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode('utf-8'))


def _following_eps(visible):
    """An original KIS house FY1/FY2 pair, never a Finnhub-implied EPS."""
    following = visible.get('following_eps')
    if ((visible.get('subject') or {}).get('currency') != 'KRW'
            or not isinstance(following, dict)
            or following.get('source_kind') != 'KIS_HOUSE_RESEARCH_NOT_CONSENSUS'):
        return None
    if following.get('unit') != 'KRW_PER_SHARE' or following.get('use') != 'VALUATION_CONTEXT_ONLY':
        return None
    fy1 = [row for row in visible.get('denominators', ())
           if row.get('kind') == 'FY1_EPS' and row.get('origin') == 'REPORTED_ESTIMATE'
           and row.get('observed_on') == following.get('estdate')
           and row.get('unit') == 'CURRENCY_PER_CURRENT_TRADED_SHARE']
    if len(fy1) != 1:
        return None
    item = fy1[0]
    a, b = item.get('period'), following.get('period')
    if (not isinstance(a, str) or not isinstance(b, str)
            or not re.fullmatch(r'\d{4}\.(0[1-9]|1[0-2])E', a)
            or not re.fullmatch(r'\d{4}\.(0[1-9]|1[0-2])E', b)
            or int(b[:4]) != int(a[:4]) + 1 or a[4:] != b[4:]
            or not _day(following.get('estdate')) or not item.get('ref_id')
            or not isinstance(following.get('fy1_receipt_sha256'), str)
            or not re.fullmatch(r'[0-9a-f]{64}', following['fy1_receipt_sha256'])):
        return None
    fv1, fv2 = _decimal(item.get('value')), _decimal(following.get('value'))
    if fv1 is None or fv2 is None or fv1 <= 0 or fv2 < 0:
        return None
    return dict(same_house_same_vintage_change_pct=_pct(fv2-fv1, fv1),
                FY1_ref=item['ref_id'], FY1_period=a, following_period=b,
                observed_on=following['estdate'], scope='NOT_INDEPENDENT_ESTIMATE')


# Preserve the original ratio groups before adding any optional P2 supplement.
# The separate liability categories must not be added together or reclassified as
# interest-bearing debt. These are literal scale comparisons, not valuation.
_SUPPLEMENTAL_RATIOS = (
    ('dividends_payable_to_total_liabilities_pct', 'dividends_payable_current', 'liabilities', 'instant'),
    ('current_long_term_debt_to_assets_pct', 'long_term_debt_current', 'assets', 'instant'),
    ('noncurrent_long_term_debt_to_assets_pct', 'long_term_debt_noncurrent', 'assets', 'instant'),
    ('current_assets_to_current_liabilities_pct', 'current_assets', 'current_liabilities', 'instant'),
    ('reported_interest_expense_to_operating_income_pct', 'interest_expense', 'operating_income', 'quarter'),
    ('reported_interest_expense_to_operating_income_pct', 'interest_expense', 'operating_income', 'YTD'),
)


def _balance_prior_links(descriptions, records):
    """Use only the explicit admitted same-filing earlier-balance links.

    The upstream owner has already validated exact original occurrences.
    Recheck the visible ref/metric/scope and both endpoints before deriving
    an earlier ratio. Never calendar-match, infer a fiscal-year-end or growth.
    """
    originals = defaultdict(list)
    for description in descriptions:
        row = description.get('observation')
        if isinstance(row, dict) and isinstance(row.get('ref_id'), str):
            originals[row['ref_id']].append(description)
    links = defaultdict(lambda: defaultdict(set))
    for description in descriptions:
        row = description.get('observation')
        if not isinstance(row, dict):
            continue
        obs = row.get('observation')
        if not isinstance(obs, dict):
            continue
        proof = obs.get('reported_balance_comparison')
        if (row.get('kind') != 'REPORTED_ABSOLUTE_CONTEXT_ONLY' or not isinstance(proof, dict)
                or proof.get('scope') != 'SAME_FILING_EARLIER_BALANCE_CONTEXT_ONLY'
                or proof.get('valuation_denominator_eligible') is not False
                or proof.get('direction_eligible') is not False
                or not isinstance(proof.get('comparison'), dict)):
            continue
        key = proof.get('current_ref')
        if not isinstance(key, str):
            continue
        owners = originals.get(key, [])
        if len(owners) != 1:
            continue
        curr, prev = list(_records(owners)), list(_records([description]))
        if len(curr) != 1 or len(prev) != 1:
            continue
        scope, cm, cv, cr = curr[0]
        prior, pm, pv, pr = prev[0]
        comparison = proof['comparison']
        if (scope[:4] != prior[:4] or scope[2:4] != ('sec_companyfacts_entity_wide', 'instant')
                or scope[-1] != 'current' or prior[-1] != 'prior' or cm != pm
                or not prior[5] < scope[5] or scope[5] != comparison.get('current_as_of')
                or prior[5] != comparison.get('earlier_as_of')
                or records.get(scope, {}).get(cm) != (cv, cr)
                or records.get(prior, {}).get(pm) != (pv, pr)):
            continue
        links[scope][prior].add(cm)
    # Conflicting independently visible earlier columns cannot be combined.
    return {scope: (prior, metrics) for scope, choices in links.items()
            if len(choices) == 1 for prior, metrics in choices.items()}


def _extend_supplemental_ratios(output, records, selected, descriptions, *, financial=False):
    links = _balance_prior_links(descriptions, records)
    for role, scope in selected.items():
        current = records[scope]
        prior_scope, linked = links.get(scope, (None, set()))
        prior = records.get(prior_scope, {})
        index = next(i for i, g in enumerate(output['groups']) if g['period_role'] == role)
        additions = [r for r in _SUPPLEMENTAL_RATIOS if r[3] == role]
        if role == 'instant' and prior_scope is not None:
            # Existing current metrics can gain a *separate literal* earlier
            # comparison. Never substitute or remove any existing ratio.
            additions += [(name, a, b, role) for name, a, b, roles in _RATIOS
                          if role in roles and a in linked and b in linked]
        for name, a, b, _ in additions:
            if financial and name in _FINANCIAL_INDUSTRIAL_RATIOS:
                continue
            if a not in current or b not in current:
                continue
            av, ar = current[a]
            bv, br = current[b]
            c = _pct(av, bv) if av >= 0 else None
            if c is None:
                continue
            original = output['groups'][index]
            existing = original['ratios'].get(name)
            if existing is not None and existing != [c]:
                continue
            p = None
            if a in linked and b in linked and a in prior and b in prior:
                pav, par = prior[a]
                pbv, pbr = prior[b]
                p = _pct(pav, pbv) if pav >= 0 else None
            # Try complete current/earlier pair first, then current-only.
            # Cap is unchanged; do not evict prior P2 groups or refs for room.
            for with_prior in ([True, False] if p is not None else [False]):
                if existing is not None and not with_prior:
                    break
                group = deepcopy(original)
                group['ratios'][name] = [c, p] if with_prior else [c]
                refs = {a: [ar], b: [br]}
                if with_prior:
                    if group.get('prior_period') not in (None, list(prior_scope[4:6])):
                        continue
                    group['prior_period'] = list(prior_scope[4:6])
                    refs[a].append(par)
                    refs[b].append(pbr)
                if any(group['operand_refs'].get(metric, owned)[:len(owned)] != owned
                       and owned[:len(group['operand_refs'].get(metric, []))] != group['operand_refs'].get(metric, [])
                       for metric, owned in refs.items()):
                    continue
                for metric, owned in refs.items():
                    if len(owned) > len(group['operand_refs'].get(metric, [])):
                        group['operand_refs'][metric] = owned
                output['groups'][index] = group
                if _bytes(output) <= MAX_BYTES:
                    break
                output['groups'][index] = original


def build_basis_review(descriptions, visible):
    """Bounded context-only arithmetic, deterministically ordered, no new refs."""
    from app.services.dart_financial_sector import has_financial_sector_context
    financial = has_financial_sector_context(d.get('observation') for d in descriptions)
    records = _records_by_scope(descriptions)
    reported_priors, conflicting_priors = _sec_reported_priors(descriptions, records)
    existing_growth = {}
    for d in descriptions:
        row = d.get('observation')
        if not isinstance(row, dict) or row.get('kind') != 'REPORTED_COMPARISON':
            continue
        x = row.get('observation')
        if isinstance(x, dict) and (value := _decimal(x.get('growth_pct'))) is not None:
            existing_growth[d.get('ref_id')] = value
    output = dict(version=VERSION, scope='ARITHMETIC_CONTEXT_ONLY_NO_NEW_EVIDENCE',
                  order='ratio values=current, then exact same-filing prior; reported_change=current vs prior',
                  groups=[])
    if following := _following_eps(visible):
        output['following_eps_context'] = following
    # Prioritize the latest current observations in each economic domain,
    # rather than making large inventories of metrics or older vintages.
    order = {'quarter': 0, 'YTD': 1, 'instant': 2}
    ranked = sorted((s for s in records if s[-1] == 'current'),
                    key=lambda s: (order[s[3]], -_day(s[5]).toordinal(), s))
    selected = {}
    for scope in ranked:
        role = scope[3]
        if role in selected:
            continue
        previous = _prior_key(scope)
        # Where a SEC owner explicitly linked a different comparative period,
        # don't substitute the old calendar key. Start from current-only.
        if (scope in conflicting_priors or
                scope in reported_priors and reported_priors[scope] != previous):
            previous = None
        group = _group(records[scope], records.get(previous, {}), scope, previous, existing_growth, financial=financial)
        if not group:
            continue
        # Retain entire groups, not partial operands. Later smaller groups can
        # still fit the new block's cap; the full original context is unchanged.
        output['groups'].append(group)
        if _bytes(output) > MAX_BYTES:
            output['groups'].pop()
            continue
        selected[role] = scope

    # First preserve the baseline groups within the same byte budget. Enrich
    # a group with verified fiscal comparisons only if the complete updated
    # block still fits, rather than displacing a current balance/cash group.
    for scope in ranked:
        role = scope[3]
        previous = reported_priors.get(scope)
        if (previous is None or previous == _prior_key(scope)
                or not _equal_week_fiscal_pair(scope, previous)
                or role in selected and selected[role] != scope):
            continue
        group = _group(records[scope], records[previous], scope, previous, existing_growth, financial=financial)
        if not group:
            continue
        groups = output['groups']
        output['groups'] = sorted([g for g in groups if g['period_role'] != role] + [group],
                                  key=lambda g: order[g['period_role']])
        if _bytes(output) > MAX_BYTES:
            output['groups'] = groups
            continue
        selected[role] = scope
    _extend_supplemental_ratios(output, records, selected, descriptions, financial=financial)
    if not output['groups'] and 'following_eps_context' not in output:
        return None
    return output


# Prompt-only optional magnitude appendix for fresh integrated review. Do not
# change basis_review, its cap, source permissions or canonical/routed inputs.
MAGNITUDE_CONTEXT_VERSION = 'BUSINESS_MAGNITUDE_CONTEXT_V1'
MAGNITUDE_APPENDIX_MAX_BYTES = 2048
# Explicit source-selected IFRS/DART roles. Other taxonomies, scopes and
# durations need their own verified role mapping; never infer one by name.
_MAGNITUDE_ROLES = {
    'owners_parent_net_income': 'ifrs-full_profitlossattributabletoownersofparent',
    'noncontrolling_net_income': 'ifrs-full_profitlossattributabletononcontrollinginterests',
    'income_before_tax': 'ifrs-full_profitlossbeforetax',
    'income_tax_expense': 'ifrs-full_incometaxexpensecontinuingoperations',
    'finance_income': 'ifrs-full_financeincome',
    'finance_costs': 'ifrs-full_financecosts',
    'other_gains': 'dart_othergains',
    'other_losses': 'dart_otherlosses',
    'equity_method_profit_loss': 'ifrs-full_shareofprofitlossofassociatesandjointventuresaccountedforusingequitymethod',
}
_MAGNITUDE_COMPONENTS = {
    'operating_income': (('operating_income', 1),),
    'net_finance_income_effect': (('finance_income', 1), ('finance_costs', -1)),
    'net_other_income_effect': (('other_gains', 1), ('other_losses', -1)),
    'equity_method_effect': (('equity_method_profit_loss', 1),),
    'tax_expense_effect': (('income_tax_expense', -1),),
    'noncontrolling_income_effect': (('noncontrolling_net_income', -1),),
}
_MAGNITUDE_GUIDANCE = (
    'MAGNITUDE REVIEW (optional source arithmetic). [signed current-minus-prior amount, positions] '
    'uses the stated currency/duration and zero-based valuation_assumptions.evidence positions; '
    'cite original aliases, not positions. Net components use current/prior positive then subtracted account. '
    'Partial/compact components are not totals; overlapping subtotals are not additive. '
    'Size informs judgment, not recurrence, annualization, normalized EPS, ROE, required return, value or exact hypothetical inputs. '
    'Existing optional assumptions and numeric prose rules unchanged.\n'
)


def _visible_magnitude_rows(context):
    """Resolve exact visible original rows, not prompt-provided amounts or aliases."""
    from app.services.unified_snapshot_contract import digest

    if context.get('decision_mode') != 'EVIDENCE_BASED':
        return []
    v = context.get('valuation_assumptions')
    if not isinstance(v, dict) or not isinstance(v.get('subject'), dict):
        return []
    subject = v['subject']
    assessment = _day(subject.get('assessment_date'))
    if (not assessment or not isinstance(subject.get('currency'), str)
            or subject['currency'] not in _CURRENCIES
            or subject.get('ticker') != context.get('ticker') or not subject.get('ticker')):
        return []
    economic = context.get('economic_context')
    observations = economic.get('observations') if isinstance(economic, dict) else None
    if not isinstance(observations, list) or any(not isinstance(r, dict) for r in observations):
        return []
    by_ref = {r.get('ref_id'): r for r in observations
              if isinstance(r.get('ref_id'), str) and r['ref_id']}
    if len(by_ref) != len(observations):
        return []
    seen_aliases, seen_sources = set(), set()
    resolved = []
    evidence = v.get('evidence') or []
    if not isinstance(evidence, list):
        return []
    for i, item in enumerate(evidence):
        if not isinstance(item, dict) or item.get('role') != 'BUSINESS_CONTEXT':
            continue
        refs, alias = item.get('source_refs'), item.get('ref_id')
        if not (isinstance(refs, list) and len(refs) == 1 and isinstance(refs[0], str)
                and isinstance(alias, str) and refs[0] in by_ref):
            continue
        row = by_ref[refs[0]]
        try:
            exact_alias = 'source-business:' + digest(row)
        except (TypeError, ValueError):
            continue
        if alias != exact_alias or ('observation' in item and item['observation'] != row):
            continue
        if alias in seen_aliases or refs[0] in seen_sources:
            return []
        seen_aliases.add(alias)
        seen_sources.add(refs[0])
        x = row.get('observation')
        as_of = _day(row.get('as_of'))
        if (not isinstance(x, dict) or x.get('currency') != subject['currency']
                or not isinstance(x.get('statement_basis'), str) or x['statement_basis'] not in _SCOPES
                or (x.get('source_ticker') is not None and x['source_ticker'] != subject['ticker'])
                or not as_of or as_of > assessment):
            continue
        # Source owners' effective date must not be brought forward; any
        # explicit filing date also must be valid and within the assessment.
        if any(x.get(k) is not None and not isinstance(x[k], str)
               for k in ('metric', 'period_type', 'period_role', 'current_prior_role')):
            continue
        filed = x.get('filing_date', x.get('filed_date'))
        if filed is not None and (not _day(filed) or _day(filed) > assessment):
            continue
        if x.get('period_end') and (_day(x['period_end']) != as_of):
            continue
        resolved.append((i, dict(ref_id=alias, role='BUSINESS_CONTEXT', source_refs=refs, observation=row)))
    return resolved


def _magnitude_records(context):
    """Exact DART source roles for a full or partial attribution bridge."""
    from app.services.dart_financial_sector import has_financial_sector_context

    subject = context['valuation_assumptions']['subject']
    assessment = _day(subject.get('assessment_date'))
    if has_financial_sector_context((context.get('economic_context') or {}).get('observations') or []):
        return {}
    grouped = defaultdict(lambda: defaultdict(list))
    for i, description in _visible_magnitude_rows(context):
        row = description['observation']
        x = row['observation']
        as_of = _day(row['as_of'])
        if x.get('statement_basis') != 'consolidated':
            continue
        metric, kind = x.get('metric'), row.get('kind')
        if kind == 'REPORTED_COMPARISON' and metric == 'operating_income':
            # Existing comparison owner has already bound the DART source and
            # compatible period, but use it only if its subject actually agrees.
            if (x.get('source_ticker') != subject['ticker']
                    or not isinstance(x.get('issuer_id'), str) or not x['issuer_id'].startswith('DART:')
                    or x.get('period_type') != 'single_quarter'):
                continue
            doc = x.get('source_receipt')
            entries = [('current', x.get('period_start'), x.get('period_end'), x.get('current_value')),
                       ('prior', x.get('prior_period_start'), x.get('prior_period_end'), x.get('prior_comparable_value'))]
        elif kind == 'REPORTED_OPERATING_CONTEXT_ONLY' and metric in _MAGNITUDE_ROLES:
            semantic = x.get('semantic')
            if (x.get('selection_version') != 'DART_REPORTED_EARNINGS_CONTEXT_V1'
                    or x.get('period_role') != 'single_quarter' or x.get('unit') != subject['currency']
                    or not isinstance(semantic, str) or semantic.lower() != _MAGNITUDE_ROLES[metric]
                    or not (filed := _day(x.get('filing_date'))) or filed > assessment
                    or x.get('current_prior_role') not in ('current', 'prior')
                    or x.get('source_column') != ('thstrm_amount' if x['current_prior_role'] == 'current'
                                                  else 'frmtrm_q_amount')):
                continue
            doc = x.get('source_document_id')
            entries = [(x['current_prior_role'], x.get('period_start'), x.get('period_end'), x.get('value'))]
        else:
            continue
        if not isinstance(doc, str) or not doc:
            continue
        for pos, start, end, raw in entries:
            a, b, val = _day(start), _day(end), _decimal(raw)
            if (a is None or b is None or val is None or a >= b or b > assessment
                    or (pos == 'current' and b != as_of)
                    or (kind == 'REPORTED_OPERATING_CONTEXT_ONLY' and b != as_of)):
                continue
            # Exact reporting units only; no fabricated currency conversions,
            # imputed signs (e.g. signed losses), rounding or annualization.
            if metric in ('finance_costs', 'other_gains', 'other_losses') and val < 0:
                continue
            grouped[(doc, subject['currency'], 'consolidated', 'quarter', start, end, pos)][metric].append((val, i))
    return {scope: {m: items[0] for m, items in metrics.items() if len(items) == 1}
            for scope, metrics in grouped.items()}


def _magnitude_number(value):
    if value == value.to_integral_value():
        return int(value)
    # Preserve a non-integral reported value exactly rather than a binary float.
    return format(value, 'f')


def _attribution_magnitude_context(context):
    """Optional same-filing quarter delta bridge; no new evidence or assumptions."""
    groups = _magnitude_records(context)
    ranked = sorted((s for s in groups if s[-1] == 'current'),
                    key=lambda s: (-_day(s[5]).toordinal(), s))
    # If equally recent filings have different receipts or fiscal starts, do
    # not arbitrate which one is economically authoritative for this appendix.
    if not ranked or sum(s[5] == ranked[0][5] for s in ranked) != 1:
        return None
    scope = ranked[0]
    prior_scope = _prior_key(scope)
    current, prior = groups[scope], groups.get(prior_scope, {})
    paired = set(current) & set(prior)
    if 'owners_parent_net_income' not in paired:
        return None

    def delta(terms):
        change = sum((current[m][0] - prior[m][0]) * sign for m, sign in terms)
        positions = [i for m, _ in terms for i in (current[m][1], prior[m][1])]
        return [_magnitude_number(change), positions]

    components = {name: delta(terms) for name, terms in _MAGNITUDE_COMPONENTS.items()
                  if {m for m, _ in terms} <= paired}
    if not components:
        return None
    result = dict(document=scope[0], currency=scope[1], statement_basis=scope[2],
                  period_role=scope[3], period=list(scope[4:6]), prior_period=list(prior_scope[4:6]),
                  parent_income_change=delta((('owners_parent_net_income', 1),)),
                  component_changes=components, reconciliation='PARTIAL_COMPONENTS_ONLY')
    # Require both period subtotals to reconcile EXACTLY before treating the
    # changes as a complete bridge. Signed noncontrolling income is not parent
    # income; reported before-tax vs continuing-operations tax must reconcile.
    if 'income_before_tax' in paired and len(components) == len(_MAGNITUDE_COMPONENTS):
        complete = True
        for rows in (current, prior):
            operating_to_pretax = sum(rows[m][0] * sign for name, terms in _MAGNITUDE_COMPONENTS.items()
                                       if name not in ('tax_expense_effect', 'noncontrolling_income_effect')
                                       for m, sign in terms)
            parent = rows['income_before_tax'][0] - rows['income_tax_expense'][0] - rows['noncontrolling_net_income'][0]
            complete &= (operating_to_pretax == rows['income_before_tax'][0]
                         and parent == rows['owners_parent_net_income'][0])
        if complete:
            result['reconciliation'] = 'EXACT_BOTH_PERIODS'
            result['before_tax_income_change'] = delta((('income_before_tax', 1),))
    # Only arithmetic shares of a positive reported parent-income increase;
    # neither the share nor the signed change is an annual earnings factor.
    parent_change = current['owners_parent_net_income'][0] - prior['owners_parent_net_income'][0]
    if parent_change > 0:
        shares = {name: _pct(sum((current[m][0] - prior[m][0]) * sign for m, sign in terms), parent_change)
                  for name, terms in _MAGNITUDE_COMPONENTS.items() if name in components}
        if all(p is not None for p in shares.values()):
            result['pct_of_positive_parent_income_change'] = shares
    return result


def _subtotal_magnitude_context(context):
    """Fallback: comparable reported subtotals, NOT a component attribution."""
    resolved = _visible_magnitude_rows(context)
    descriptions = [d for _, d in resolved]
    index = {d['ref_id']: i for i, d in resolved}
    records = _records_by_scope(descriptions)
    linked, conflicting = _sec_reported_priors(descriptions, records)
    ranked = sorted((s for s in records if s[-1] == 'current' and s[3] in ('quarter', 'YTD')),
                    key=lambda s: (s[3] != 'quarter', -_day(s[5]).toordinal(), s))
    # Existing generic source-owner roles only. Do not invent an SEC or
    # financial-sector before-tax/parent identity or map an unnamed subtotal.
    for scope in ranked:
        if scope in conflicting or sum((s[3], s[5]) == (scope[3], scope[5]) for s in ranked) != 1:
            continue
        prior_scope = _prior_key(scope)
        if scope in linked and linked[scope] != prior_scope:
            alternative = linked[scope]
            if not _equal_week_fiscal_pair(scope, alternative):
                continue
            prior_scope = alternative
        current, prior = records[scope], records.get(prior_scope, {})
        paired = set(current) & set(prior)
        if ('operating_income' not in paired
                or not ({'owners_parent_net_income', 'net_income'} & paired)):
            continue
        # Never imply that total/consolidated net income equals parent income.
        changes = {}
        for metric in ('operating_income', 'owners_parent_net_income', 'net_income'):
            if metric in paired:
                cv, cr = current[metric]
                pv, pr = prior[metric]
                changes[metric] = [_magnitude_number(cv - pv), [index[cr], index[pr]]]
        return dict(document=scope[0], currency=scope[1], statement_basis=scope[2],
                    period_role=scope[3], period=list(scope[4:6]), prior_period=list(prior_scope[4:6]),
                    overlapping_subtotal_changes=changes, reconciliation='NO_COMPONENT_ATTRIBUTION')
    return None


def build_magnitude_context(context):
    """Optional source-owned magnitude view, no new model input or authority."""
    v = context.get('valuation_assumptions')
    if not isinstance(v, dict) or not isinstance(v.get('subject'), dict) or not _visible_magnitude_rows(context):
        return None
    from decimal import localcontext
    # Owner's operands may have large currency units; ensure exact identities
    # are not made true by the default decimal context's rounding.
    with localcontext() as arithmetic:
        arithmetic.prec = 80
        return _attribution_magnitude_context(context) or _subtotal_magnitude_context(context)


def magnitude_prompt(regular, method_schemas):
    """All-or-none, deterministic bounded prompt appendix; never a QC gate."""
    views = {}
    for ticker, row in sorted(regular.items()):
        if (not method_schemas.get(ticker, {}).get('properties')
                or not (row.get('valuation_assumptions') or {}).get('basis_review')):
            continue
        if view := build_magnitude_context(row):
            views[ticker] = view
    if not views:
        return ''
    def format_views(items):
        return _MAGNITUDE_GUIDANCE + json.dumps(dict(version=MAGNITUDE_CONTEXT_VERSION, subjects=items),
                                                  ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                                                  allow_nan=False)

    # First preserve all subjects' complete available arithmetic. Then remove
    # optional percentages for all subjects equally. If still over budget,
    # retain the parent/operating change and largest absolute additional
    # component per subject (the compact projection cannot be a total).
    appendix = format_views(views)
    if len(appendix.encode('utf-8')) <= MAGNITUDE_APPENDIX_MAX_BYTES:
        return appendix
    no_shares = {t: {k: v for k, v in view.items() if k != 'pct_of_positive_parent_income_change'}
                 for t, view in views.items()}
    appendix = format_views(no_shares)
    if len(appendix.encode('utf-8')) <= MAGNITUDE_APPENDIX_MAX_BYTES:
        return appendix
    compact = deepcopy(no_shares)
    for view in compact.values():
        if 'component_changes' not in view:
            continue
        comp = view['component_changes']
        largest = sorted((k for k in comp if k != 'operating_income'),
                         key=lambda k: (-abs(Decimal(str(comp[k][0]))), k))[:1]
        keep = set(largest) | {'operating_income'}
        view['component_changes'] = {k: v for k, v in comp.items() if k in keep}
        view['reconciliation'] = 'COMPACT_COMPONENTS_ONLY'
        view.pop('before_tax_income_change', None)
    appendix = format_views(compact)
    # Still no per-ticker selection: if even the compact summaries cannot fit,
    # leave the existing basis/evidence/prompt untouched, not a QC failure.
    return appendix if len(appendix.encode('utf-8')) <= MAGNITUDE_APPENDIX_MAX_BYTES else ''
