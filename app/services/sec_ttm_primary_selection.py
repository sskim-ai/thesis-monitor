"""Nominate extra primary documents, not EPS values or share-basis approval."""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation


_NAMES = ('form', 'accessionNumber', 'primaryDocument', 'filingDate', 'reportDate', 'acceptanceDateTime')
_EPS_TAGS = ('EarningsPerShareDiluted', 'EarningsPerShareBasic')


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _available(filing, cutoff):
    try:
        accepted = datetime.fromisoformat(filing['acceptanceDateTime'])
    except (TypeError, ValueError):
        return False
    # Acceptance is a necessary witness, not the public release timestamp.
    return accepted.utcoffset() is not None and accepted <= cutoff


def _latest_periods(facts, cutoff_day):
    periods = {}
    for row in facts:
        start, end, filed = (_date(row.get(k)) for k in ('start', 'end', 'filed'))
        if not start or not end or not filed or not start <= end <= filed <= cutoff_day:
            continue
        days = (end - start).days + 1
        if not (77 <= days <= 105 or 350 <= days <= 378):
            continue
        try:
            value = Decimal(str(row['val']))
        except (KeyError, InvalidOperation):
            continue
        if not value.is_finite():
            continue
        versions = periods.setdefault((start, end), {})
        versions.setdefault(filed, set()).add((row.get('accn'), value))
    selected = {}
    for (start, end), versions in periods.items():
        filed = max(versions)
        distinct = versions[filed]
        if len(distinct) == 1:
            accn, _ = next(iter(distinct))
            selected.setdefault(end, []).append((start, filed, accn))
    return selected


def select_ttm_primaries(discovery, companyfacts, plan, business_filings):
    allow = plan.get('sec_ttm_accessions')
    cap = plan.get('sec_ttm_slot_cap', 0)
    if not (allow or cap) or not companyfacts or not business_filings:
        return []
    if any(str(parent.get('cik') or '').lstrip('0') != plan['issuer'].lstrip('0')
           for parent in (companyfacts, discovery)):
        return []
    recent = discovery.get('filings', {}).get('recent', {})
    columns = [recent.get(k) for k in _NAMES]
    if not all(isinstance(c, list) for c in columns) or len({len(c) for c in columns}) != 1:
        return []
    index = {}
    for values in zip(*columns, strict=True):
        row = dict(zip(_NAMES, values, strict=True))
        key = row['accessionNumber']
        if key in index:
            index[key] = None
        else:
            index[key] = row
    cutoff = datetime.fromisoformat(plan['cutoff'])
    cutoff_day = _date(plan['cutoff'][:10])
    current = next((f for f in business_filings if f['role'] == 'current'), None)
    end = _date(current['reportDate']) if current else None
    existing = {f['accessionNumber'] for f in business_filings}
    current_source = index.get(current['accessionNumber']) if current else None
    if not end or not current_source or not _available(current_source, cutoff):
        return []

    def nomination(selected):
        by_accn = {}
        for _, filed, accession in selected:
            row = index.get(accession)
            if (not row or row['form'] not in plan['forms']
                    or _date(row['filingDate']) != filed or not _available(row, cutoff)):
                return None
            report = _date(row['reportDate'])
            if (not report or not 0 <= (end - report).days <= 380
                    or not plan['begin'] <= row['filingDate'] <= plan['cutoff'][:10]):
                return None
            if accession not in existing:
                if not cap and accession not in allow:
                    return None
                by_accn[accession] = {k: row[k] for k in _NAMES if k != 'acceptanceDateTime'}
        if cap and len(by_accn) > cap:
            return None
        return [dict(row, role='ttm_operand') for row in by_accn.values()]

    facts = companyfacts.get('facts', {}).get('us-gaap', {})
    for metric in _EPS_TAGS:
        periods = _latest_periods(facts.get(metric, {}).get('units', {}).get('USD/shares', []), cutoff_day)
        annual = [r for r in periods.get(end, ()) if 350 <= (end - r[0]).days + 1 <= 378]
        if len(annual) == 1 and (chosen := nomination(annual)) is not None:
            return chosen
        quarters, until = [], end
        while len(quarters) < 4:
            here = [r for r in periods.get(until, ()) if 77 <= (until - r[0]).days + 1 <= 105]
            if len(here) != 1:
                break
            quarters.append(here[0])
            until = here[0][0] - timedelta(days=1)
        if len(quarters) == 4 and 350 <= (end - until).days <= 378:
            chosen = nomination(reversed(quarters))
            if chosen is not None:
                return chosen
    if cap:
        # Many US filers report annual and cumulative EPS, but not a separate
        # fourth quarter. Retain the latest annual original as an observation,
        # NOT an annual-minus-YTD synthetic EPS or a qualified TTM.
        for metric in _EPS_TAGS:
            periods = _latest_periods(facts.get(metric, {}).get('units', {}).get('USD/shares', []), cutoff_day)
            for annual_end in sorted(periods, reverse=True):
                if not 0 < (end - annual_end).days <= 380:
                    continue
                annual = [r for r in periods[annual_end] if 350 <= (annual_end - r[0]).days + 1 <= 378
                          and index.get(r[2]) and index[r[2]]['form'].split('/')[0] == '10-K'
                          and _date(index[r[2]]['reportDate']) == annual_end]
                if len(annual) == 1:
                    chosen = nomination(annual)
                    if chosen is not None:
                        return chosen
    return []
