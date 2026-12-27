"""Bank reporting comparisons from same-accession entity-wide SEC amounts.

Bank net revenue is not industrial sales revenue. No amount is substituted for
operating income, and neither a sector/ticker guess nor a lone taxonomy tag
establishes a bank comparison. This code only extends the bounded fresh SEC owner.
"""
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import re

from app.services.sec_primary_inline_financial import (
    InlineDocument, INLINE, INSTANCE, qname, context_value, descendants, content,
)
from app.services.unified_run_artifacts import sha256_bytes
from app.services.unified_snapshot_contract import digest

CONTRACT = 'sec-bank-reported-comparison-v1'
METRICS = {
    'bank_net_revenue': 'RevenuesNetOfInterestExpense',
    'bank_net_interest_income': 'InterestIncomeExpenseNet',
    'bank_noninterest_income': 'NoninterestIncome',
    'bank_noninterest_expense': 'NoninterestExpense',
    'bank_credit_loss_provision': 'ProvisionForLoanLeaseAndOtherLosses',
    'bank_pretax_income': 'IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest',
}
REVENUE_SET = tuple(METRICS)[:3]
COST_SET = tuple(METRICS)[3:]


def _raw_items(payload, metric, filing):
    selected = []
    units = payload['facts'].get('us-gaap', {}).get(METRICS[metric], {}).get('units', {})
    for unit, entries in units.items():
        for i, item in enumerate(entries):
            if item.get('accn') == filing['accessionNumber']:
                selected.append(dict(item=item, unit=unit, ordinal=i))
    return selected


def _periods(items, filing, cutoff):
    result = {}
    report_end = date.fromisoformat(filing['reportDate'])
    filed = date.fromisoformat(filing['filingDate'])
    if report_end > filed or filed > cutoff or filing['form'] not in {'10-Q', '10-K'}:
        return result
    for entry in items:
        item, unit = entry['item'], entry['unit']
        try:
            start, end = [date.fromisoformat(item[k]) for k in ('start', 'end')]
            days = (end - start).days + 1
            if (not start < end <= report_end
                    or not (end == report_end or 330 <= (report_end-end).days <= 400)):
                continue
            if (filing['form'] == '10-Q' and not 70 <= days <= 105
                    or filing['form'] == '10-K' and not 364 <= days <= 371):
                continue
            key = (item['start'], item['end'])
        except (ValueError, KeyError, TypeError):
            continue
        result.setdefault(key, []).append(entry)
    return result


def _inline_exact(raw, issuer, keys):
    """Reuse existing SEC inline context parser; only exact requested contexts."""
    doc = InlineDocument()
    doc.feed(raw.decode('utf-8', errors='strict'))
    contexts, units, facts = {}, {}, {}
    for node in doc.captures:
        kind = node['name']
        if kind == (INSTANCE, 'context'):
            contexts.setdefault(node['attrs'].get('id'), []).append(node)
        elif kind == (INSTANCE, 'unit'):
            units.setdefault(node['attrs'].get('id'), []).append(node)
    exact_contexts = {}
    for cid, nodes in contexts.items():
        if len(nodes) != 1 or not cid:
            continue
        try:
            c = context_value(nodes[0])
        except (TypeError, ValueError):
            continue
        period = (c['period_start'], c['period_end'])
        if c['issuer_cik'] == issuer and period in keys:
            exact_contexts[cid] = period
    for node in doc.captures:
        if node['name'][0] not in INLINE:
            continue
        attrs = node['attrs']
        ns, concept = qname(attrs.get('name'), node['ns'])
        cid = attrs.get('contextref')
        if (concept not in METRICS.values() or cid not in exact_contexts
                or not re.fullmatch(r'https?://(?:fasb\.org|xbrl\.us)/us-gaap/\d{4}(?:-\d{2}-\d{2})?', ns)):
            continue
        key = (concept, exact_contexts[cid])
        try:
            if not attrs.get('id') or attrs.get('continuedat') or any(
                    k.endswith(':nil') and v != 'false' for k,v in attrs.items()):
                raise ValueError('invalid inline bank value')
            unit = units.get(attrs.get('unitref'), [])
            measures = [n for n in descendants(unit[0]) if n['name'] == (INSTANCE,'measure')] if len(unit) == 1 else []
            if len(measures) != 1 or any(n['name'] == (INSTANCE, 'divide') for n in descendants(unit[0])):
                raise ValueError('invalid inline bank unit')
            currency_ns, currency = qname(content(measures[0]), measures[0]['ns'])
            if currency_ns != 'http://www.xbrl.org/2003/iso4217' or currency != 'USD':
                raise ValueError('invalid inline bank currency')
            format_ns, fmt = qname(attrs.get('format', ''), node['ns'])
            if attrs.get('format') and (fmt != 'num-dot-decimal' or not re.fullmatch(
                    r'https?://www\.xbrl\.org/inlineXBRL/transformation/\d{4}-\d{2}-\d{2}', format_ns)):
                raise ValueError('unsupported inline bank format')
            scale = int(attrs.get('scale', '0'))
            literal = content(node)
            if (str(scale) != attrs.get('scale','0') or not -12 <= scale <= 12
                    or attrs.get('sign','') not in {'','-'}
                    or ('decimals' in attrs and 'precision' in attrs)
                    or any(v != 'INF' and not re.fullmatch(r'-?\d+',v)
                           for k,v in attrs.items() if k in {'decimals','precision'})
                    or not re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?',literal)):
                raise ValueError('invalid inline bank number')
            value = Decimal(literal.replace(',','')) * Decimal(10) ** scale
            if attrs.get('sign') == '-':
                value = -value
            if not value.is_finite() or value != value.to_integral_value():
                raise ValueError('nonintegral inline bank amount')
            facts.setdefault(key, []).append(dict(inline_id=attrs['id'], context_id=cid,
                namespace=ns, concept=concept, unit=currency, value=int(value), literal=literal,
                scale=scale, sign=attrs.get('sign',''), ordinal=node['ordinal']))
        except (ValueError, InvalidOperation, TypeError, IndexError):
            # A matching entity-wide cell that cannot be interpreted cannot
            # disappear to make a surviving occurrence look unique.
            facts.setdefault(key, []).append(None)
    return facts


def _qualify(payload, *, companyfacts_sha, primary_bytes, filing, issuer, cutoff):
    """Produce strict current and prior occurrence groups from actual source bytes."""
    if (str(payload.get('cik','')).lstrip('0') != issuer.lstrip('0')
            or filing.get('form') not in {'10-Q','10-K'}):
        return {}
    raw = {m: _periods(_raw_items(payload, m, filing), filing, cutoff) for m in METRICS}
    pairs = [k for k in raw['bank_net_revenue'] if k[1] == filing['reportDate']]
    prior = [k for k in raw['bank_net_revenue'] if k[1] != filing['reportDate']]
    if len(pairs) != 1 or len(prior) != 1:
        return {}
    current, previous = pairs[0], prior[0]
    starts, ends = [date.fromisoformat(k[0]) for k in (current,previous)], [date.fromisoformat(k[1]) for k in (current,previous)]
    # Only ordinary year-on-year calendar comparisons here; do not infer fiscal
    # week normalization or synthesize missing periods.
    if ((starts[0]-starts[1]).days not in {365,366}
            or (ends[0]-ends[1]).days not in {365,366}
            or (ends[0]-starts[0]).days != (ends[1]-starts[1]).days):
        return {}
    try:
        inline = _inline_exact(primary_bytes, issuer.zfill(10), {current,previous})
    except (UnicodeError, ValueError):
        return {}
    primary_sha = sha256_bytes(primary_bytes)
    result = {}
    for period in (current,previous):
        group = {}
        for metric,concept in METRICS.items():
            items = raw[metric].get(period, ())
            if len(items) != 1:
                continue
            entry = items[0]
            item = entry['item']
            values = inline.get((concept,period), [])
            val = item.get('val')
            if (entry['unit'] != 'USD' or type(val) is not int
                    or item.get('form') != filing['form'] or item.get('filed') != filing['filingDate']
                    or type(item.get('fy')) is not int
                    or (filing['form'] == '10-Q' and item.get('fp') not in {'Q1','Q2','Q3'})
                    or (filing['form'] == '10-K' and item.get('fp') != 'FY')
                    or not values or any(not v or v['value'] != val for v in values)
                    or len({v['context_id'] for v in values}) != 1):
                continue
            cell = min(values, key=lambda v:v['ordinal'])
            occurrence = dict(contract=CONTRACT, concept=concept, metric=metric,
                issuer_cik=issuer.zfill(10), source_document_id=filing['accessionNumber'],
                source_document_type=filing['form'], source_filing_date=filing['filingDate'],
                period_start=period[0], period_end=period[1], currency='USD', value=val,
                source_payload_sha256=companyfacts_sha, companyfacts_ordinal=entry['ordinal'],
                companyfacts_occurrence=item, primary_document_sha256=primary_sha,
                primary_inline_occurrence=cell)
            occurrence['occurrence_sha256'] = digest(occurrence)
            group[metric] = occurrence
        if not all(m in group for m in REVENUE_SET):
            return {}
        a,b,c = (group[m]['value'] for m in REVENUE_SET)
        if a != b+c:
            return {}
        if all(m in group for m in COST_SET):
            expense,provision,pretax = (group[m]['value'] for m in COST_SET)
            if a-expense-provision != pretax:
                for m in COST_SET: group.pop(m,None)
        else:
            for m in COST_SET: group.pop(m,None)
        result[period[1]] = group
    return result


def attach(rows, payload, *, companyfacts_raw, documents, plan):
    """Attach qualified bank witnesses to transient legacy snapshots; no DB columns."""
    if not payload.get('facts', {}).get('us-gaap', {}).get(METRICS['bank_net_revenue']):
        return
    from app.services.bounded_financial_acquisition import sec_base
    current = [d for d in documents if d['filing'].get('role') == 'current'
               and d['url'] == sec_base(plan, d['filing']) + d['filing']['primaryDocument']]
    if len(current) != 1:
        return
    doc = current[0]
    filing = doc['filing']
    groups = _qualify(payload, companyfacts_sha=sha256_bytes(companyfacts_raw),
        primary_bytes=doc['raw'], filing=filing, issuer=plan['issuer'],
        cutoff=date.fromisoformat(plan['cutoff'][:10]))
    # No partial current/prior attachment. Existing snapshot and freshness
    # owners must already identify the exact same filing/period tuple.
    selected = {}
    for end,group in groups.items():
        role = 'annual' if filing['form'] == '10-K' else 'single-quarter'
        matches = [r for r in rows if r.source_filing_id == filing['accessionNumber']
                   and str(r.financial_period_end) == end and r.period_scope == role
                   and r.currency == 'USD' and not r.normalization_method]
        if len(matches) != 1:
            return
        selected[end] = matches[0]
    if len(selected) != 2:
        return
    from app.services.sec_business_field_quality_service import reported_comparison_quality
    latest, prior = [selected[end] for end in sorted(selected, reverse=True)]
    # Existing usable industrial comparisons retain their exact prior meaning.
    # This extension only fills a demonstrably missing mandatory business basis.
    ordinary = reported_comparison_quality(formal=latest,comparison=prior,ticker=latest.ticker,
        cutoff=date.fromisoformat(plan['cutoff'][:10]),allow_annual=True)
    if ordinary['comparative_observations']:
        return
    for end,row in selected.items():
        group = groups[end]
        raw_fields = json.loads(row.raw_financial_fields)
        for metric, occurrence in group.items():
            raw_fields.append(dict(field=metric, bank_occurrence=occurrence,
                source_row_identity=occurrence['occurrence_sha256'], source_payload_sha256=occurrence['source_payload_sha256'],
                source_document_id=occurrence['source_document_id'], source_document_type=occurrence['source_document_type'],
                source_filing_date=occurrence['source_filing_date'], source_reported_value=occurrence['value'],
                currency=occurrence['currency'], unit='USD', taxonomy='us-gaap', concept=occurrence['concept'],
                issuer_cik=occurrence['issuer_cik'], period_start=occurrence['period_start'], period_end=occurrence['period_end'],
                duration_days=(date.fromisoformat(occurrence['period_end'])-date.fromisoformat(occurrence['period_start'])).days))
        row.raw_financial_fields = json.dumps(raw_fields)


def witnesses(row):
    return {r['field']:r for r in json.loads(row.raw_financial_fields or '[]') if r.get('field') in METRICS}


def _verify_witness(row, metric, witness):
    occurrence = witness['bank_occurrence']
    item = occurrence['companyfacts_occurrence']
    cell = occurrence['primary_inline_occurrence']
    start,end,filed = (date.fromisoformat(occurrence[k]) for k in ('period_start','period_end','source_filing_date'))
    days = (end-start).days+1
    if (occurrence['contract'] != CONTRACT or occurrence['metric'] != metric or occurrence['concept'] != METRICS[metric]
            or occurrence['occurrence_sha256'] != digest({k:v for k,v in occurrence.items() if k != 'occurrence_sha256'})
            or witness['source_row_identity'] != occurrence['occurrence_sha256']
            or any(witness[k] != occurrence[k] for k in ('source_document_id','source_document_type','source_filing_date',
                    'source_payload_sha256','concept','issuer_cik','period_start','period_end','currency'))
            or witness['source_reported_value'] != occurrence['value'] or witness['taxonomy'] != 'us-gaap'
            or any(not re.fullmatch('[0-9a-f]{64}', occurrence[k]) for k in ('source_payload_sha256','primary_document_sha256'))
            or not re.fullmatch(r'\d{10}',occurrence['issuer_cik'])
            or occurrence['source_document_id'] != row.source_filing_id or filed != row.filing_date
            or end != row.financial_period_end or not start < end <= filed
            or type(occurrence['value']) is not int or row.currency != witness['currency'] or witness['unit'] != 'USD'
            or item['start'] != occurrence['period_start'] or item['end'] != occurrence['period_end']
            or item['accn'] != row.source_filing_id or item['form'] != occurrence['source_document_type']
            or item['filed'] != occurrence['source_filing_date'] or item['val'] != occurrence['value']
            or cell['concept'] != occurrence['concept'] or cell['unit'] != witness['unit'] or cell['value'] != occurrence['value']
            or not (row.period_scope == 'single-quarter' and item['form'] == '10-Q' and 70 <= days <= 105
                    or row.period_scope == 'annual' and item['form'] == '10-K' and 364 <= days <= 371)):
        raise ValueError('sec_bank_witness_invalid')
    return occurrence


def errors(row, metric):
    """Reuse original snapshot taint; bank fields cannot clear another field's error."""
    original = json.loads(row.financial_hard_errors or '[]')
    if original or row.provider != 'sec_companyfacts' or row.normalization_method or row.financial_statement_basis_warning or row.period_mapping_validation_failed or row.margin_quality_review:
        return original or ['sec_bank_source_taint']
    try:
        raw = json.loads(row.raw_financial_fields)
        required = REVENUE_SET + (COST_SET if metric in COST_SET else ())
        selected = {}
        for name in required:
            found = [r for r in raw if r.get('field') == name]
            if len(found) != 1:
                raise ValueError('sec_bank_witness_absent_or_ambiguous')
            selected[name] = _verify_witness(row,name,found[0])
        base = selected['bank_net_revenue']
        if any(any(v[k] != base[k] for k in ('issuer_cik','source_document_id','source_document_type',
                'source_filing_date','period_start','period_end','currency','source_payload_sha256','primary_document_sha256'))
                for v in selected.values()):
            raise ValueError('sec_bank_incompatible_context')
        a,b,c = (selected[m]['value'] for m in REVENUE_SET)
        if a != b+c:
            raise ValueError('sec_bank_net_revenue_reconciliation')
        if metric in COST_SET:
            expense,provision,pretax = (selected[m]['value'] for m in COST_SET)
            if a-expense-provision != pretax:
                raise ValueError('sec_bank_pretax_reconciliation')
        return []
    except (KeyError,TypeError,ValueError,InvalidOperation):
        return ['sec_bank_lineage_unverified']


def value(row, metric):
    selected = witnesses(row).get(metric)
    return selected['source_reported_value'] if selected else None
