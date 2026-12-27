"""Read exact named regulatory table cells; do not normalize unknown windows."""
from datetime import date
import calendar
import re

from app.services.dart_financial_sector import VERSION
from app.services.dart_business_tables import compact, _numeric, _number, _reported_ratio


# A source fiscal label with an unresolved stand-alone/cumulative window is an
# as-of anchor for the label ONLY, never a duration or point-in-time balance.
LABEL_ROLE = 'reported_period_label_only'


def _date_label(header, start, end, *, balance=False):
    """Explicit calendar fiscal label only; no 'current' or term-only guessing."""
    h = compact(header)
    q = re.fullmatch(r'(20\d\d)년([1-4])분기(?:말)?', h)
    half = re.fullmatch(r'(20\d\d)년(?:상반기|반기)(?:말)?', h)
    annual = re.fullmatch(r'(20\d\d)년(?:말)?', h)
    if q:
        year, month = int(q[1]), int(q[2])*3
    elif half:
        year, month = int(half[1]), 6
    elif annual:
        year, month = int(annual[1]), 12
    else:
        return None
    t = date(year, month, calendar.monthrange(year, month)[1]).isoformat()
    if (t > end or int(end[:4]) - year > 1 or (t >= start and t != end)
            or (not balance and h.endswith('말'))):
        return None
    return t


def _qualified_headers(headers, start, end, *, balance=False):
    # At least one uniquely current column, and only unambiguous exact fiscal
    # labels. The rate window can still remain unknown; see LABEL_ROLE.
    candidates = [(i, t) for i, label in enumerate(headers)
        if i and (t := _date_label(label, start, end, balance=balance))]
    current = [i for i, t in candidates if t == end]
    if len(current) != 1:
        return []
    # Limit optional historical values to the same fiscal quarter or the
    # preceding year end for balance ratios. Never derive YoY/growth here.
    eligible = [(i, t) for i, t in candidates if t == end or t[5:] == end[5:]
                or (balance and t[5:] == '12-31')]
    if len({t for _, t in eligible}) != len(eligible):
        return []
    return sorted(eligible, key=lambda it: it[1], reverse=True)[:2]


def _rows_with_label(rows, pattern):
    return [r for r in rows if re.fullmatch(pattern, compact(r[0].text))]


def bank_kpis(rows, headers, section, scope, owner, prior, raw_unit, qualifiers,
              start, end):
    if not owner or scope != 'business_section':
        return []
    result = []
    caption = compact(' '.join(t for t in prior if '단위' not in t))
    note = compact(' '.join(qualifiers))
    if (re.search(r'수익성지표|수익성비율', caption)
            and re.fullmatch(r'\(?단위[:：][%％]\)?', compact(raw_unit))
            and re.search(r'은행업감독업무시행세칙', note)):
        # Explicit bank regulatory reporting convention + named company and
        # printed headers. NIM is NOT an assumed average balance calculation;
        # ROE is only used when the note actually establishes annualization.
        cols = _qualified_headers(headers, start, end)
        definitions = [(r'명목순이자마진\(NIM\)', 'bank_net_interest_margin')]
        if re.search(r'ROA[,·/]?ROE[:：]?연환산기준|ROE[:：]?연환산기준', note, re.I):
            definitions.append((r'자기자본순이익률\(ROE\)', 'bank_return_on_equity'))
        for pattern, metric in definitions:
            matches = _rows_with_label(rows, pattern)
            if len(matches) != 1:
                continue
            row = matches[0]
            for i, anchor in cols:
                value = _numeric(row[i].text.rstrip('%％'))
                if value is None or abs(value) > 100 or row[i] in row[:i]:
                    continue
                qualifications = ['공시 표기 기간 기준 · 지표의 독립 분기 또는 누적 산정 기간 미확정',
                                  '은행업감독업무시행세칙 기준']
                if metric == 'bank_return_on_equity':
                    qualifications.append('공시상 연환산 기준')
                record = _number(metric, owner, value, ('pct', 1), raw_unit,
                    (LABEL_ROLE, anchor, anchor), row[i], headers[i], row[0].text,
                    section, scope, qualifications)
                record['selection_version'] = VERSION
                result.append((68 if anchor==end else 62, (metric, owner, scope, anchor), record))
    # Asset-quality ratio: require printed ratio AND exact named loan balance
    # numerator/denominator, matching the printed rounding. Reject ambiguous
    # totals and heterogeneous units; no guess based on a percent-looking row.
    if (not re.search(r'고정이하여신비율|자산건전성현황', caption)
            or not re.fullmatch(r'\(?단위[:：](?:조원|십억원|억원|백만원|천원|원)[,·][%％]\)?', compact(raw_unit))):
        return result
    cols = _qualified_headers(headers, start, end, balance=True)
    gross = _rows_with_label(rows, r'총여신(?:\([A-Za-z]+\))?')
    nonperforming = _rows_with_label(rows, r'고정이하여신(?:잔액)?(?:\([A-Za-z]+\))?')
    ratios = _rows_with_label(rows, r'고정이하여신비율(?:\([A-Za-z]+/[A-Za-z]+\))?')
    # The simple form has exactly three unambiguous totals. A multi-row table
    # with a merged first cell is supported only through its literal 합계 rows.
    if len(gross) == len(nonperforming) == len(ratios) == 1:
        g, n, r = gross[0], nonperforming[0], ratios[0]
        # If formula labels are supplied, check literal references.
        formula = re.fullmatch(r'고정이하여신비율\(([A-Za-z]+)/([A-Za-z]+)\)', compact(r[0].text))
        if formula and (not compact(n[0].text).endswith('('+formula[1]+')')
                        or not compact(g[0].text).endswith('('+formula[2]+')')):
            return result
    else:
        totals = [r for r in rows if len(r)>2 and compact(r[1].text)=='합계']
        gs = _rows_with_label(totals, r'총여신')
        ns = _rows_with_label(totals, r'고정이하여신고정이하여신비율')
        if len(gs)!=1 or len(ns)!=2 or ns[0][0]!=ns[1][0] or ns[0][1].text != ns[1][1].text:
            return result
        g,n,r=gs[0],ns[0],ns[1]
        if rows.index(n) >= rows.index(r):
            return result
    for i, anchor in cols:
        own, total = _numeric(n[i].text), _numeric(g[i].text)
        if type(own) is not int or type(total) is not int:
            continue
        value = _reported_ratio(r[i].text, own, total)
        if value is None:
            continue
        metric = 'nonperforming_loan_ratio'
        record = _number(metric, owner, value, ('pct', 1), raw_unit,
            ('point_in_time', anchor, anchor), r[i], headers[i], r[0].text,
            section, scope, ['공시 총여신 대비 고정이하여신 비율 확인'])
        record['source_text'] += f' | {n[0].text} {n[i].text} / {g[0].text} {g[i].text}'
        record['selection_version'] = VERSION
        result.append((69 if anchor==end else 63, (metric, owner, scope, anchor), record))
    return result
