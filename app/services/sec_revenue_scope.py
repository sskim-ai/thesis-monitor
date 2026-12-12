"""Narrow documentary reconciliation of two SEC revenue semantic scopes.

Only the bounded acquisition owner supplies the captured primary filing. The
Company Facts amount remains the selected observation. A caption/label or a
larger number alone never resolves a conflict; unproved cases retain the old
fail-closed behavior. No new reported metric or valuation grant is produced.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re

from app.services.sec_foreign_statement_boundary_service import Document, boundary, text
from app.services.sec_primary_inline_financial import (
    INLINE, INSTANCE, InlineDocument, content, descendants, monetary_value, qname,
)

BROAD = 'Revenues'
CONTRACT = 'RevenueFromContractWithCustomerExcludingAssessedTax'
_CONCEPTS = {BROAD, CONTRACT}
_STATEMENT = re.compile(
    r'(?:condensed )?consolidated (?:interim )?statements? of '
    r'(?:income(?: \(loss\))?|operations(?: \(loss\))?|earnings|profit or loss)', re.I)
_TOTAL_LABEL = re.compile(r'(?:total )?(?:net )?(?:revenues?|sales)(?: to external customers)?', re.I)
_NOTE_TOTAL_LABEL = re.compile(
    r'(?:total (?:net )?(?:revenues?|sales)(?: to external customers)?|'
    r'(?:net )?(?:revenues?|sales) to external customers)', re.I)
_CONTRACT_LABEL = re.compile(
    r'(?:net )?(?:revenues?|sales) from contracts with customers(?: \(ASC\s*606\))?', re.I)
_INCOME_CONCEPTS = {'GrossProfit', 'CostOfRevenue', 'CostOfGoodsAndServicesSold',
                    'OperatingIncomeLoss', 'ProfitLoss', 'NetIncomeLoss'}


def _walk(node):
    yield node
    for child in node['children']:
        yield from _walk(child)


def _ancestor(node, tag):
    while node is not None and node['tag'] != tag:
        node = node['parent']
    return node


def _visible(node):
    while node is not None:
        attrs = node['attrs']
        if ('hidden' in attrs or node['tag'].split(':')[-1] in {'hidden', 'header'}
                or re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', attrs.get('style', ''), re.I)):
            return False
        node = node['parent']
    return True


def _period(node, issuer):
    """Exact entity-wide duration; role/duration eligibility remains with selector."""
    nodes = list(descendants(node))
    def one(local):
        matches = [n for n in nodes if n['name'] == (INSTANCE, local)]
        if len(matches) != 1:
            raise ValueError('revenue_scope_context_ambiguous')
        return matches[0]
    entity = one('identifier')
    if (entity['attrs'].get('scheme') not in {'http://www.sec.gov/CIK', 'https://www.sec.gov/CIK'}
            or not re.fullmatch(r'\d{1,10}', content(entity))
            or content(entity).zfill(10) != str(issuer).zfill(10)
            or any(n['name'][1] in {'segment', 'scenario', 'explicitmember', 'typedmember'} for n in nodes)):
        raise ValueError('revenue_scope_context_not_entity_wide')
    start, end = (date.fromisoformat(content(one(k))) for k in ('startdate', 'enddate'))
    if not start < end:
        raise ValueError('revenue_scope_period_invalid')
    return start.isoformat(), end.isoformat()


def primary_revenue_cells(raw, *, issuer, filing):
    """Return exact inline witnesses, not a financial projection or permission.

    Uses the existing structural caption and inline context/unit/amount parsers.
    Unsupported or ambiguous documentary layouts simply leave the conflict intact.
    """
    if filing.get('form') not in {'10-Q', '10-K'} or not re.fullmatch(
            r'\d{10}-\d{2}-\d{6}', str(filing.get('accessionNumber', ''))):
        return {}
    try:
        html = raw.decode('utf-8')
        structural, inline = Document(), InlineDocument()
        structural.feed(html)
        inline.feed(html)
    except (UnicodeError, ValueError):
        return {}
    nodes = list(_walk(structural.root))
    by_path = {n['path']: n for n in nodes}
    dom_ids, inline_ids, contexts, units = (defaultdict(list) for _ in range(4))
    for n in nodes:
        if n['attrs'].get('id'):
            dom_ids[n['attrs']['id']].append(n)
    for n in inline.captures:
        ident = n['attrs'].get('id')
        if not ident:
            continue
        if n['name'] == (INSTANCE, 'context'):
            contexts[ident].append(n)
        elif n['name'] == (INSTANCE, 'unit'):
            units[ident].append(n)
        elif n['name'][0] in INLINE and n['name'][1] == 'nonfraction':
            inline_ids[ident].append(n)
    captions, groups = {}, defaultdict(list)
    for ident, matches in inline_ids.items():
        if len(matches) != 1 or len(dom_ids[ident]) != 1:
            continue
        n, dom = matches[0], dom_ids[ident][0]
        a = n['attrs']
        namespace, concept = qname(a.get('name', ''), n['ns'])
        if not re.fullmatch(r'https?://fasb\.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?', namespace):
            continue
        if concept not in _CONCEPTS | _INCOME_CONCEPTS:
            continue
        row = _ancestor(dom, 'tr')
        table = _ancestor(dom, 'table')
        if (row is None or table is None or not _visible(dom)
                or _ancestor(row, 'table') is not table):
            continue
        cells = [c for c in row['children'] if c['tag'] in {'td', 'th'}]
        if not cells or _ancestor(dom, 'td') is cells[0] or _ancestor(dom, 'th') is cells[0]:
            continue
        ctx, unit = contexts[a.get('contextref')], units[a.get('unitref')]
        if len(ctx) != 1 or len(unit) != 1:
            continue
        try:
            start, end = _period(ctx[0], issuer)
            currency, _, _, _, value = monetary_value(n, unit[0])
        except (ValueError, TypeError, KeyError, InvalidOperation):
            continue
        path = table['path']
        if path not in captions:
            info = boundary(table)
            # Unit is proven by the exact inline cell, not the legacy foreign
            # text-unit parser. Require the structurally owned full caption.
            captions[path] = (info.get('statement_basis') == 'consolidated'
                and 'statement_caption_ownership_unresolved' not in info['denial_reasons']
                and any(_STATEMENT.fullmatch(text(by_path[p])) for p in info['metadata_dom_paths']))
        groups[(start, end, currency)].append(dict(concept=concept, value=value,
            id=ident, context_ref=a['contextref'], row_label=text(cells[0]),
            row_path=row['path'], table_path=path, ordinal=n['ordinal'], primary=captions[path]))
    return dict(document_sha256=sha256(raw).hexdigest(), filing=dict(filing), groups=dict(groups))


def resolve_revenue_scope(peers, evidence):
    """Select only the proved primary-statement scope, or return no resolution."""
    if not evidence or not peers:
        return None
    filing = evidence['filing']
    # Never discard conflicting values, units, dates, filings, or taxonomies
    # within a scope. Only this exact two-concept distinction is supported.
    if any(p.get('_taxonomy') != 'us-gaap' or p.get('_concept') not in _CONCEPTS
           or p.get('accn') != filing['accessionNumber'] or p.get('form') != filing['form']
           or p.get('filed') != filing['filingDate'] for p in peers):
        return None
    periods = {(p.get('start'), p.get('end'), p.get('_unit')) for p in peers}
    if len(periods) != 1:
        return None
    key, = periods
    try:
        if any(isinstance(p.get('val'), bool) or not isinstance(p.get('val'), (int, float)) for p in peers):
            return None
        amounts = {c: {Decimal(str(p['val'])) for p in peers if p['_concept'] == c} for c in _CONCEPTS}
        if any(len(values) != 1 or not next(iter(values)).is_finite() for values in amounts.values()):
            return None
    except (InvalidOperation, ValueError):
        return None
    rows = evidence['groups'].get(key, [])
    # Documentary values must agree with both complete Company Facts scopes.
    if any(r['value'] not in amounts[r['concept']] for r in rows if r['concept'] in _CONCEPTS):
        return None
    main = [r for r in rows if r['primary'] and r['concept'] == BROAD and _TOTAL_LABEL.fullmatch(r['row_label'])]
    if len({r['table_path'] for r in main}) != 1 or any(r['primary'] and r['concept'] == CONTRACT for r in rows):
        return None
    if not any(r['primary'] and r['table_path'] == main[0]['table_path'] and r['concept'] in _INCOME_CONCEPTS for r in rows):
        return None
    note_pairs = [(part, total) for part in rows for total in rows
        if part['concept'] == CONTRACT and not part['primary'] and _CONTRACT_LABEL.fullmatch(part['row_label'])
        and total['concept'] == BROAD and not total['primary'] and _NOTE_TOTAL_LABEL.fullmatch(total['row_label'])
        and part['table_path'] == total['table_path'] and part['context_ref'] == total['context_ref']
        and part['row_path'] != total['row_path'] and part['ordinal'] < total['ordinal']]
    if not note_pairs:
        return None
    # The chosen witnesses are deterministic; duplicated agreeing evidence is
    # not treated as new revenue. No amount ordering or subtraction is used.
    selected = min(main, key=lambda r: r['ordinal'])
    part, total = min(note_pairs, key=lambda pair: (pair[0]['ordinal'], pair[1]['ordinal']))
    def witness(r):
        return {**r, 'value': str(r['value'])}
    proof = dict(document_sha256=evidence['document_sha256'], filing=filing,
        period_start=key[0], period_end=key[1], currency=key[2],
        primary_total=witness(selected), disaggregation_component=witness(part),
        disaggregation_total=witness(total), reason='DISTINCT_REPORTED_REVENUE_SCOPES')
    return [p for p in peers if p['_concept'] == BROAD], proof
