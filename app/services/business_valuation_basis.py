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
