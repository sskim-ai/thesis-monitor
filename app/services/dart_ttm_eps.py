"""Select four directly reported, comparable KR ordinary EPS quarters from a filing."""
from calendar import monthrange
from collections import defaultdict
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from app.services.dart_business_tables import amount_digits, compact
from app.services.filing_per_share import empty_method, period_role


def _quarters(end):
    try:
        last = date.fromisoformat(end)
    except (TypeError, ValueError):
        return []
    if last.day != monthrange(last.year, last.month)[1]:
        return []
    periods = []
    for _ in range(4):
        month = last.year * 12 + last.month - 3
        start = date(month // 12, month % 12 + 1, 1)
        periods.insert(0, (start.isoformat(), last.isoformat()))
        last = start - timedelta(days=1)
    return periods


def _reported_value(row):
    printed = re.sub(r'(?:\(원\)|원)$', '', str(row.get('source_literal', '')).strip())
    raw = amount_digits(printed)
    if raw is None or len(raw.partition('.')[2]) != row.get('displayed_decimal_places'):
        return None
    try:
        amount = Decimal(raw)
        if amount != Decimal(str(row['value'])):
            return None
    except (InvalidOperation, KeyError):
        return None
    return amount


def _available(row, cutoff):
    """A day-only Korean filing is usable on that day only with an actual prior capture."""
    cutoff = str(cutoff)
    day = row.get('publication_date')
    if not day:
        return False
    try:
        limit = datetime.fromisoformat(cutoff)
        as_of = limit.astimezone(ZoneInfo('Asia/Seoul')).date() if limit.tzinfo else limit.date()
        filed = date.fromisoformat(day)
        if filed != as_of:
            return filed < as_of
        captured = datetime.fromisoformat(row.get('retrieved_at') or '')
        return (limit.tzinfo is not None and captured.tzinfo is not None and captured <= limit
                and captured.astimezone(ZoneInfo('Asia/Seoul')).date() == filed)
    except (TypeError, ValueError):
        return False


def reported_quarter_ttm(observations, *, security, period_end, cutoff):
    """Sum four dated cells as presented on the same share basis in one CFS EPS table."""
    periods = _quarters(period_end)
    result = empty_method('FOUR_REPORTED_STANDALONE_QUARTERS_INCOMPLETE')
    if not periods:
        return dict(result, reasons=['CURRENT_REPORT_PERIOD_END_UNRESOLVED'])
    # The producer supplies only the current verified filing. Keep issuer, class
    # and source bindings here as the selected cells become denominator operands.
    identity = ('ticker', 'corp_code', 'canonical_security_id')
    if (security.get('security_type') != 'common_stock' or security.get('exchange') != 'KRX'
            or not all(security.get(k) for k in identity)):
        return dict(result, reasons=['TRADED_ORDINARY_SECURITY_UNRESOLVED'])
    available = defaultdict(list)
    for row in observations:
        span = (row.get('period_start'), row.get('period_end'))
        if (span not in periods or row.get('period_type') != 'QUARTER'
                or row.get('statement_basis') != 'CFS' or row.get('subject_class') != 'ORDINARY'
                or row.get('profit_scope') != 'TOTAL' or row.get('currency') != 'KRW'
                or not row.get('xml_unit_confirmed') or row.get('unit') != 'KRW/shares' or row.get('unit_scale') != 1
                or any(row.get(k) != security[k] for k in identity)
                or not row.get('accession') or not row.get('xml_sha256') or not row.get('occurrence_id')
                or not all(isinstance(row.get(k), int) for k in ('table_offset', 'row_index'))
                or not row.get('publication_date')
                or span[1] > row['publication_date'] or not _available(row, cutoff)):
            continue
        available[row.get('metric'), span].append(row)

    missing, reasons = {}, []
    for metric in ('diluted_eps', 'basic_eps'):
        quarter_rows = [available[metric, span] for span in periods]
        missing[metric] = [dict(period_start=p[0], period_end=p[1]) for p, rows in zip(periods, quarter_rows)
                           if not rows]
        if missing[metric]:
            continue
        # Never rescue an obsolete cell when another eligible vintage superseded it.
        tables, by_quarter = None, []
        for rows in quarter_rows:
            latest = max(row['publication_date'] for row in rows)
            rows = [r for r in rows if r['publication_date'] == latest]
            values = {_reported_value(r) for r in rows}
            if None in values or len(values) != 1 or len({(r['accession'], r['xml_sha256']) for r in rows}) != 1:
                reasons.append('REPORTED_QUARTER_EPS_VALUE_OR_VINTAGE_CONFLICT')
                break
            # Cross-filing price series cannot establish the retrospective share
            # basis of four EPS amounts. Require all four in one dated EPS table.
            same_basis = defaultdict(list)
            for r in rows:
                axis = r.get('series_axis', 'row')
                series_index = r['column'] if axis == 'column' else r['row_index']
                same_basis[r['accession'], r['xml_sha256'], r['table_offset'], axis, series_index].append(r)
            keys = {table for table, cells in same_basis.items()
                    if len({r['occurrence_id'] for r in cells}) == 1 and not any(re.search(
                        r'(?:분할|병합|무상증자|권리락|소급조정|재작성)(?:이?전)|조정전|미조정|소급미반영',
                        compact(r.get('column_header','') + r.get('row_header',''))) for r in cells)}
            tables = keys if tables is None else tables & keys
            by_quarter.append(same_basis)
        else:
            if not tables:
                reasons.append('REPORTED_QUARTERS_COMMON_SHARE_PRESENTATION_BASIS_UNRESOLVED')
                continue
            table = min(tables)
            selected = [min(rows[table], key=lambda r: r['occurrence_id']) for rows in by_quarter]
            ids = [row['occurrence_id'] for row in selected]
            if len(set(ids)) != 4 or period_role(periods[0][0], period_end) != 'ANNUAL':
                reasons.append('FOUR_DISTINCT_QUARTER_OCCURRENCES_REQUIRED')
                continue
            amount = sum(_reported_value(r) for r in selected)
            return dict(result, qualified=True, value=float(amount), currency='KRW',
                        period_start=periods[0][0], period_end=period_end,
                        publication_date=selected[0]['publication_date'],
                        method='DART_FOUR_QUARTER_REPORTED_' + metric.upper(),
                        occurrence_ids=ids, evidence_refs=[table[1], *ids], reasons=[],
                        share_basis='SAME_FILING_SAME_TABLE_REPORTED_ORDINARY_EPS',
                        observations=selected)
    if reasons:
        result['reasons'] = sorted(set(reasons))
    result['missing_quarter_periods'] = missing
    return result
