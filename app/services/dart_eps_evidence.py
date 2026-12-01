"""Read EPS periods in verified DART consolidated tables. Summary columns keep their publication vintage."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from calendar import monthrange
from datetime import date
import re

from app.services.dart_business_report import _areas, _blocks, _CELL, _cover, _grid, plain
from app.services.dart_business_tables import amount_digits, compact
from app.services.unified_snapshot_contract import digest


_CONCEPT = re.compile(r'ifrs-full_(Basic|Diluted)EarningsLossPerShare(FromContinuingOperations|FromDiscontinuedOperations)?$')
_CONTEXT = re.compile(r'([CP])FY(\d{4})d(TQQ|TQA|HQ|HA|FQ|FQA|FY|Y)_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember(.*)$')
_ORDINARY = '_ifrs-full_ClassesOfShareCapitalAxis_ifrs-full_OrdinarySharesMember'
_DATE_RANGE = re.compile(r'[(]?(20\d\d)[./-](\d{1,2})[./-](\d{1,2})\.?[~∼–](20\d\d)[./-](\d{1,2})[./-](\d{1,2})\.?[)]?')
_MONTH_RANGE = re.compile(r'[(]?(20\d\d)년(\d{1,2})월[~∼–](\d{1,2})월[)]?')
_WON = re.compile(r'(?:단위[:：]원[)）]|[（(]원[）)]|(?:^|[\d)])원$)')
_MONEY_UNIT = re.compile(r'단위[:：]([^()（）]+)[)）]?')
_SUMMARY_TITLE = re.compile(r'연결요약재무|요약연결재무|요약별도재무|별도요약재무|요약재무(?:정보|제표)')
_EPS_LABEL = re.compile(r'주당(?:분기|반기|당기)?(?:순)?(?:이익|손실|손익)')


def _range(text):
    label = compact(text)
    m = _DATE_RANGE.fullmatch(label)
    try:
        if m:
            parts = list(map(int, m.groups()))
            return date(*parts[:3]), date(*parts[3:])
        m = _MONTH_RANGE.fullmatch(label)
        if m:
            year, first, last = map(int, m.groups())
            return date(year, first, 1), date(year, last, monthrange(year, last)[1])
    except ValueError:
        pass
    return None


def _duration(period):
    first, last = period
    if first.day != 1 or first > last or last.day != monthrange(last.year, last.month)[1]:
        return None
    n = 12 * (last.year-first.year) + last.month-first.month+1
    return {3:'QUARTER', 6:'INTERIM_CUMULATIVE', 9:'INTERIM_CUMULATIVE', 12:'ANNUAL'}.get(n)


def _covered_period(ctx, headers, first, end, term):
    prefix, year, suffix, _ = ctx.groups()
    shift = int(prefix == 'P')
    if int(year) != end.year-shift:
        return None
    # A report's fiscal calendar may cross a calendar-year boundary.
    start_year, end_year = first.year-shift, end.year-shift
    until = date(end_year, end.month, monthrange(end_year,end.month)[1])
    start = date(start_year, first.month, 1)
    months = 12*(end.year-first.year)+end.month-first.month+1
    permitted = {3:{'FQ','FQA'},6:{'HQ','HA'},9:{'TQQ','TQA'},12:{'FY','Y'}}
    if suffix not in permitted.get(months, ()):
        return None
    span = re.findall(r'제(\d+)기',compact(' '.join(headers)))
    if span and (not term or set(span) != {str(int(term)-shift)}):
        return None
    quarterly = suffix in {'FQ','TQQ','HQ'}
    explicit_years = set(re.findall(r'(20\d{2})년', ' '.join(headers)))
    if explicit_years and explicit_years != {year}:
        return None
    duration_label = headers[-1] if headers else ''
    if ('3개월' in duration_label and not quarterly and months != 3) or ('누적' in duration_label and quarterly and months != 3):
        return None
    if quarterly:
        q = until.year*12 + until.month-3
        start = date(q//12,q%12+1,1)
    return start, until


def _labels(row, i):
    # Merged labels precede the values. Never treat another class/value column as a row label.
    labels = []
    for c in row[:i]:
        if c.context or c.fact or amount_digits(re.sub(r'(?:\(원\)|원)$','',compact(c.text))) is not None:
            break
        if c.text and c.text not in labels:
            labels.append(c.text)
    return ' '.join(labels)


def _methods(label, inherited):
    if not _EPS_LABEL.search(label) or re.search(r'가중평균|계산에사용|주식수|산정에사용',label):
        return []
    if '기본' in label and '희석' in label:
        return ['basic_eps','diluted_eps']
    if '기본' in label:
        return ['basic_eps']
    if '희석' in label:
        return ['diluted_eps']
    return [inherited or 'eps_method_unresolved']


def _income_scope(label):
    continuing, discontinued = '계속영업' in label, '중단영업' in label
    if continuing != discontinued:
        return 'CONTINUING' if continuing else 'DISCONTINUED'
    return 'TOTAL'


def _summary_basis(label):
    label = compact(label)
    return 'CFS' if re.search(r'연결요약재무|요약연결재무', label) else None


def _table_header(raw):
    """Recognize a presentation caption only. Data from a previous financial table is never a unit."""
    if len(raw) > 7000 or re.search(r'<T[DHUE]\b[^<>]*(?:ACONTEXT|ACODE)=',raw):
        return None
    parts = [plain(c[3]) for c in _CELL.finditer(raw) if plain(c[3])]
    if not 1 <= len(parts) <= 8:
        return None
    unit = next((p for p in parts if _MONEY_UNIT.fullmatch(compact(p).strip('()（）'))), '')
    if not unit:
        return None
    other = [compact(p) for p in parts if p != unit]
    if not all(_SUMMARY_TITLE.search(p) or re.fullmatch(r'제\d+기(?:[1-4]분기|반기)?|(?:당|전)(?:분기|반기|기)|(?:기본|희석)?주당(?:순)?(?:이익|손익|손실)',p)
               for p in other):
        return None
    return ' '.join(parts), unit


def _unit(literal, label, headers, caption):
    def units(text):
        compacted=compact(text)
        explicit=set(re.findall(r'(?:단위[:：]|[（(])(원|KRW|달러|USD|천원|백만원|억원|EUR|유로)(?:[)）]|$)',compacted))
        if _WON.search(compacted):
            explicit.add('원')
        return {'원' if u=='KRW' else u for u in explicit}
    amounts = units(literal) | units(label)
    column_units = units(headers)
    if amounts and column_units & {'USD','달러','EUR','유로'}:
        amounts |= column_units
    if amounts:
        return amounts == {'원'}, literal if units(literal) else label
    for text in (headers,caption):
        if unit := units(text):
            return unit == {'원'}, text
    return False, ''


def _rows(grid, table_offset, table_line, area, caption, bounds, common, blocked):
    start, end, term = bounds
    summary = '요약' in area
    transposed = (not summary and len(grid) >= 2 and all(_range(row[0].text) for row in grid[1:])
                  and any(_EPS_LABEL.search(compact(c.text)) for c in grid[0][1:]))
    if transposed:
        grid = list(zip(*grid))
    headers = [[] for _ in grid[0]]
    dated = [None] * len(grid[0])
    context_rows, references = [], []
    inherited = None
    for row_index, row in enumerate(grid,1):
        term_header = all(re.fullmatch(r'제\d+기(?:[1-4]분기|반기|말)?',compact(c.text)) for c in row[1:])
        if all(c.tag == 'TH' for c in row) or term_header:
            for i,c in enumerate(row):
                if c.text and c.text not in headers[i]:
                    headers[i].append(c.text)
        for i,c in enumerate(row):
            dt = _range(c.text)
            if dt:
                dated[i] = (dt,c.text,c.line)
        # Some summaries put basic/diluted in a heading immediately above the component EPS rows.
        lead = compact(row[0].text)
        if all(not c.text for c in row[1:]) and _EPS_LABEL.search(lead):
            inherited = 'basic_eps' if '기본' in lead else 'diluted_eps' if '희석' in lead else None
        elif lead and not _EPS_LABEL.search(lead):
            inherited = None
        for i, cell in enumerate(row):
            if not i or cell.tag=='TH':
                continue
            literal = compact(cell.text)
            digits = amount_digits(re.sub(r'(?:\(원\)|원)$','',literal))
            if digits is None:
                continue
            row_label = _labels(row,i)
            label = compact(row_label)
            header = ' / '.join(headers[i])
            tagged = _CONCEPT.fullmatch(cell.fact)
            if cell.fact and not tagged or (cell.line,cell.context,cell.fact) in blocked:
                continue
            context = _CONTEXT.fullmatch(cell.context) if cell.context else None
            if cell.context and not context:
                continue
            if tagged:
                metrics = ['basic_eps' if tagged[1]=='Basic' else 'diluted_eps']
                scope = {None:'TOTAL','FromContinuingOperations':'CONTINUING','FromDiscontinuedOperations':'DISCONTINUED'}[tagged[2]]
                if _EPS_LABEL.search(label) and _income_scope(label) != 'TOTAL' and _income_scope(label)!=scope:
                    continue
                if ('기본' in label and '희석' not in label and metrics==['diluted_eps'] or
                        '희석' in label and '기본' not in label and metrics==['basic_eps']):
                    continue
            else:
                metrics = _methods(label, inherited)
                if not metrics:
                    continue
                scope = _income_scope(label)
            dates = dated[i][0] if dated[i] else None
            if context:
                suffix = context[4]
                # An issuer extension can use the standard ordinary-share class axis.
                # Require both that specific axis and an explicit ordinary column header.
                ordinary_axis = re.fullmatch(r'_ifrs-full_ClassesOfOrdinarySharesAxis_[A-Za-z0-9-]+_[A-Za-z0-9]+Member',suffix)
                if suffix not in ('',_ORDINARY) and not (ordinary_axis and '보통주' in header):
                    continue
                coded = _covered_period(context,headers[i],start,end,term)
                if not coded or dates and dates!=coded:
                    continue
                dates = coded
            else:
                suffix = ''
            duration = _duration(dates) if dates else None
            if dates and (not duration or dates[1] > end):
                continue
            if not dates and not summary:
                continue
            if re.search(r'우선주|종류주',header) or '우선주' in label:
                continue
            subject = 'ORDINARY' if suffix==_ORDINARY or '보통주' in header+row_label else 'UNRESOLVED'
            if summary and (dates and (duration!='ANNUAL' or dates[1]>=start) or
                            not dates and (not term or not re.search(r'제\s*\d+\s*기',header) or
                            not any(int(n)<int(term) for n in re.findall(r'제\s*(\d+)\s*기',header)))):
                continue
            unit_ok, unit_source = _unit(cell.text,row_label,header,caption[0] if caption else '')
            # Keep unresolved summary units observable without reinterpreting million-KRW totals as EPS.
            value = float(digits) if '.' in digits else int(digits)
            role = ('prior' if summary or dates and dates[1]<start else 'current')
            for metric in metrics:
                record=dict(**common,metric=metric,role=role,period_type=duration or 'FISCAL_TERM_ONLY',
                    period_start=dates[0].isoformat() if dates else None, period_end=dates[1].isoformat() if dates else None,
                    period_header=dated[i][1] if dated[i] else header, period_header_line=dated[i][2] if dated[i] else None,
                    subject_class=subject,profit_scope=scope,currency='KRW' if unit_ok else None,
                    unit='KRW/shares' if unit_ok else None, unit_scale=1 if unit_ok else None, xml_unit_confirmed=unit_ok,
                    unit_evidence=unit_source, caption_table_line=caption[1] if caption and unit_source==caption[0] else None,
                    value=value,source_literal=cell.text,displayed_decimal_places=len(digits.partition('.')[2]),
                    section=area,table_line=table_line,table_offset=table_offset,
                    row_index=i+1 if transposed else row_index, column=row_index if transposed else i+1,
                    series_axis='column' if transposed else 'row',series_index=row_index,line=cell.line,row_header=row_label,column_header=header,
                    xml_concept=cell.fact or None,xml_context=cell.context or None,current_denominator_eligible=False)
                if summary:
                    reasons = ['CURRENT_VINTAGE_PRIOR_FISCAL_REFERENCE_ONLY']
                    if not dates:
                        reasons.append('DURATION_NOT_PRINTED_IN_SUMMARY_COLUMN')
                    if not unit_ok:
                        reasons.append('PER_SHARE_KRW_UNIT_UNRESOLVED')
                    if subject != 'ORDINARY':
                        reasons.append('SUMMARY_SHARE_CLASS_UNSTATED')
                    if metric == 'eps_method_unresolved':
                        reasons.append('BASIC_DILUTED_METHOD_UNSTATED')
                    if scope != 'TOTAL':
                        reasons.append('COMPONENT_INCOME_NOT_TOTAL_EPS')
                    record.update(method='CURRENT_VINTAGE_SUMMARY_REFERENCE', historical_public_vintage=False,
                                  reasons=reasons)
                record['occurrence_id']='valuation-occurrence:'+digest(record)
                (references if summary else context_rows).append(record)
    return context_rows, references



def _resolve_summary_terms(rows, doc, line):
    unresolved = [r for r in rows if r['period_type']=='FISCAL_TERM_ONLY']
    if not unresolved:
        return
    # Some summaries give only a fiscal term. The same term's consolidated interim
    # income header and fiscal year-end balance header together can establish its dates.
    period_start, period_end = {}, {}
    term_start = re.compile(r'제(\d+)기(?:[1-3]분기|반기)(20\d{2}\.\d{2}\.\d{2})부터20\d{2}\.\d{2}\.\d{2}까지')
    term_end = re.compile(r'제(\d+)기말(20\d{2}\.\d{2}\.\d{2})현재')
    for chapter, area, first, last in _areas(doc):
        if '재무' not in chapter or not re.fullmatch(r'(?:\d+\.)?연결재무제표',compact(area)):
            continue
        for match in _CELL.finditer(doc,first,last):
            if '제' not in match[3] or len(match[3])>220:
                continue
            literal = compact(plain(match[3]))
            for pattern, result in ((term_start,period_start),(term_end,period_end)):
                if m := pattern.fullmatch(literal):
                    try:
                        date_value = date.fromisoformat(m[2].replace('.','-'))
                    except ValueError:
                        continue
                    result.setdefault(m[1],{}).setdefault(date_value,(line(match.start()),plain(match[3])))
    for row in unresolved:
        term = re.fullmatch(r'제(\d+)기',compact(row['column_header']))
        if not term:
            continue
        starts, ends = period_start.get(term[1],{}), period_end.get(term[1],{})
        if len(starts)!=1 or len(ends)!=1:
            continue
        first,last = next(iter(starts)),next(iter(ends))
        if _duration((first,last))!='ANNUAL' or last.isoformat()>=row['publication_date']:
            continue
        row.update(period_type='ANNUAL',period_start=first.isoformat(),period_end=last.isoformat(),
                   term_period_corroboration=[starts[first],ends[last]],
                   reasons=[r for r in row['reasons'] if r!='DURATION_NOT_PRINTED_IN_SUMMARY_COLUMN'])
        row['occurrence_id']='valuation-occurrence:'+digest({k:v for k,v in row.items() if k!='occurrence_id'})

def eps_evidence(xml, proof, security):
    """Receive verified_dart_report output and a frozen security. No fetch or admission of a present denominator."""
    empty = dict(observations=[],annual_references=[],reasons=['VERIFIED_CFS_EPS_TABLE_UNAVAILABLE'])
    if (not xml or not proof or not security.get('canonical_security_id') or
            security.get('ticker') != proof.get('ticker') or security.get('corp_code') != proof.get('corp_code')):
        return empty
    try:
        doc = xml.decode('utf-8-sig')
        start, end, term = _cover(doc,proof['corp_code'],proof['report_code'])
        bounds = (date.fromisoformat(start),date.fromisoformat(end),term)
    except (ValueError,KeyError):
        return empty
    common = dict(ticker=proof['ticker'],corp_code=proof['corp_code'],canonical_security_id=security['canonical_security_id'],
        accession=proof['receipt_no'],publication_date=proof['filing_date'],publication_precision='DATE',
        retrieved_at=proof.get('retrieved_at'),xml_sha256=proof['xml_sha256'],zip_sha256=proof['zip_sha256'],xml_name=proof['xml_name'],statement_basis='CFS')
    newlines = [m.start() for m in re.finditer('\n',doc)]
    def line(pos):
        return bisect_left(newlines,pos)+1
    observations, annual = [], []
    for chapter, area, begin, finish in _areas(doc):
        summary = '요약' in area
        if '재무' not in chapter or not (summary or '연결재무제표' in compact(area)):
            continue
        basis = None if summary else 'CFS'
        groups = list(re.finditer(r'</?TABLE-GROUP(?=[\s>])[^<>]*>',doc[begin:finish]))
        starts = [begin + g.start() for g in groups]
        caption, previous_end = '', begin
        for kind,s,e in _blocks(doc,begin,finish):
            raw = doc[s:e]
            if kind=='text':
                text=plain(raw)
                if summary and _SUMMARY_TITLE.search(compact(text)):
                    basis = _summary_basis(text)
                caption=''
                previous_end=e
                continue
            previous = caption if not doc[previous_end:s].strip() else ''
            previous_end=e
            caption=''
            if found := _table_header(raw):
                heading, unit = found
                group = bisect_right(starts,s)-1
                if group>=0 and not groups[group][0].startswith('</'):
                    caption=(unit,line(s))
                if summary and _SUMMARY_TITLE.search(compact(heading)):
                    basis=_summary_basis(heading)
                continue
            if '주당' not in raw and 'EarningsLossPerShare' not in raw:
                continue
            if not basis:
                continue
            grid=_grid(raw,s,line)
            if not grid:
                continue
            blocked=set()
            for m in _CELL.finditer(raw):
                attrs=m[2]
                if 'ANEGATED="Y"' in attrs:
                    fact=re.search(r'\bACODE="([^"]+)"',attrs)
                    ctx=re.search(r'\bACONTEXT="([^"]+)"',attrs)
                    blocked.add((line(s+m.start()),ctx[1] if ctx else '',fact[1] if fact else ''))
            rows, refs = _rows(grid,s,line(s),area,previous,bounds,common,blocked)
            observations.extend(rows)
            annual.extend(refs)
    _resolve_summary_terms(annual,doc,line)
    return dict(observations=observations[:96],annual_references=annual[:32],
                reasons=[] if observations else empty['reasons'])
