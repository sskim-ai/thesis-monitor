"""Additional DART business table layouts with local unit/period proof.

The original report grid, section, and filing selection remain authoritative.
These observations have context-only rights, not valuation or direction rights.
"""
import re
from decimal import Decimal, ROUND_HALF_UP

from app.services.dart_operating_quality import VERSION
from app.services.dart_business_tables import _number, _unit, _current, compact, _numeric
from app.services.unified_snapshot_contract import digest

_TOTAL = {'합계','총계','계','총합계'}


def _amount(cell):
    n = _numeric(cell.text)
    return n if type(n) is int and n >= 0 else None


def _match_revenue(periods, role, amount, scale, *, start=None, end=None):
    matches = [p for p in periods if p['role']==role and (start is None or p['start']==start)
               and (end is None or p['end']==end)
               and (Decimal(p['value']) / scale).quantize(Decimal(1), rounding=ROUND_HALF_UP)==amount]
    return matches[0] if len(matches)==1 else None


def _record(metric, subject, cell, units, unit_label, period, header, section, scope, notes, group, *, proof=None):
    value=_amount(cell)
    if value is None:
        return None
    record=_number(metric, subject, value, units, unit_label, period, cell, header, subject, section, scope, notes)
    record.update(selection_version=VERSION, table_group=group)
    if proof:
        record['period_reconciliation']=proof
    return (80,(metric,subject,scope,period),record)


def additional_tables(rows, headers, section, scope, prior, notes, start, end, term, *, revenue_periods, caption_lines):
    """Handle explicit point-in-time order totals, grouped product sales, and
    major-customer notes. Never infer missing dates or convert currencies.
    """
    h=[compact(s) for s in headers]
    labels=[s for s in prior if re.search(r'단위\s*[:：]',s) and len(s)<=220]
    if len(labels)!=1 or not rows:
        return []
    raw_unit=labels[0]; units=_unit(raw_unit)
    group=digest([section,scope,rows[0][0].line,headers])
    # Plain amount-only order table: an explicit report-end note is required.
    # Do not treat total ordered or delivered as current-period flows.
    if (scope=='business_section' and units and units[0]=='KRW'
            and h[0] in ('품목','제품','사업부문','구분','부문') and h.count('수주잔고')==1
            and '수주총액' in h and '기납품액' in h
            and any(re.search(r'당(?:분기|반기|기)말\s*기준',n) and '수주' in n for n in notes)
            and not any(re.search(r'예상|전망|계획|별도\s*기준',n) for n in notes)):
        col=h.index('수주잔고'); total=[]; parts=[]
        for r in rows:
            name=compact(r[0].text); amount=_amount(r[col]); ordered=_amount(r[h.index('수주총액')]); delivered=_amount(r[h.index('기납품액')])
            if not name or None in (amount,ordered,delivered) or abs(ordered-delivered-amount)>1:
                return []
            (total if name in _TOTAL else parts).append((r[0].text,r[col],amount))
        if (len(total)!=1 or not parts or len({x[0] for x in parts})!=len(parts)
                or abs(sum(x[2] for x in parts)-total[0][2])>len(parts)-1):
            return []
        # Individual reported parts; the total can be independently verified.
        return [_record('closing_backlog',name,cell,units,raw_unit,('point_in_time',end,end),headers[col],section,scope,notes,group)
                for name,cell,_ in parts]
    # A table reporting currency plus a converted USD equivalent can have bare
    # KRW subtotal cells. Only accept a complete mutually-exclusive set that
    # reconciles to the explicitly reported KRW grand total and CFS revenue.
    # Do not strip foreign annotations from individual export amounts.
    if (scope=='business_section' and len(h)>=6 and h[:2]==['사업부문','매출유형']
            and h[2:4]==['품목','품목'] and any('품목별매출' in compact(s) for s in prior)):
        if not units:
            match=re.fullmatch(r'\(?단위[:：](원|천원|백만원|억원),천USD\)?',compact(raw_unit),re.I)
            units=_unit('(단위:'+match[1]+')') if match else None
        cols=[i for i,s in enumerate(headers) if i>=4 and _current(s,term,start,end)]
        if not units or units[0]!='KRW' or len(cols)!=1:
            return []
        col=cols[0]; parts=[]; total=[]; rollups=[]
        for row in rows:
            if compact(row[3].text) not in _TOTAL:
                continue
            v=_amount(row[col]); name=compact(row[2].text); top=compact(row[0].text)
            if v is None or not name or not top:
                return []
            target=total if top in _TOTAL else rollups if name.endswith(('계','합계','총계')) else parts
            target.append((row[2].text,row[col],v))
        if (len(total)!=1 or not parts or len({x[0] for x in parts})!=len(parts)
                or abs(sum(x[2] for x in parts)-total[0][2])>len(parts)-1):
            return []
        # A printed rollup must not be counted as a distinct product.
        proof=_match_revenue(revenue_periods,'current',total[0][2],units[1],start=start,end=end)
        if proof is None:
            return []
        return [_record('business_revenue',name,cell,units,raw_unit,('report_to_date',start,end),headers[col],section,scope,notes,group,proof=proof)
                for name,cell,_ in parts]
    # Major-customer table with ambiguous current/prior captions: match the
    # stated *total revenue* in the immediately preceding paragraph to the
    # same-filing CFS periods, rather than assuming a quarter or YTD.
    if scope!='consolidated' or units is None or units[0]!='KRW' or len(h)!=3 or h[1:]!=['당분기','전분기']:
        return []
    if not re.fullmatch(r'구분(?:\(주\d+\))?|고객(?:명)?',h[0]):
        return []
    captions=[s for s in prior if re.search(r'주요\s*고객',s) and '연결' in s and '수익' in s]
    if len(captions)!=1:
        return []
    caption=captions[0]
    match=re.search(r'수익\s*\(\s*당분기\s*[:：]\s*([\d,]+)\s*(원|천원|백만원|억원)\s*,\s*전분기\s*[:：]\s*([\d,]+)\s*\2\s*\)',caption)
    if not match or _unit('(단위:'+match[2]+')')!=units:
        return []
    bases=[_numeric(match[i]) for i in (1,3)]
    if any(type(v) is not int or v<=0 for v in bases):
        return []
    proof=[_match_revenue(revenue_periods,role,base,units[1]) for role,base in zip(('current','prior'),bases)]
    if not all(proof):
        return []
    a,b=proof
    if (a['start'][4:],a['end'][4:])!=(b['start'][4:],b['end'][4:]) or int(a['start'][:4])-1!=int(b['start'][:4]):
        return []
    parts=[]; totals=[]
    for r in rows:
        amounts=[_amount(c) for c in r[1:]]
        if any(v is None for v in amounts) or not r[0].text.strip():
            return []
        (totals if compact(r[0].text) in _TOTAL else parts).append((r[0].text,r,amounts))
    if (len(totals)!=1 or not parts or len({p[0] for p in parts})!=len(parts)
            or any(sum(p[2][i] for p in parts)!=totals[0][2][i] or totals[0][2][i]>bases[i] for i in range(2))):
        return []
    result=[]
    for i,p in enumerate(proof):
        period=('reported_duration',p['start'],p['end'])
        for name,row,_ in parts:
            result.append(_record('major_customer_revenue',name,row[i+1],units,raw_unit,period,headers[i+1],section,scope,notes,group,proof=p))
        result.append(_record('disclosed_customer_revenue_total','공시된 주요 고객 합계',totals[0][1][i+1],units,raw_unit,period,headers[i+1],section,scope,notes,group,proof=p))
    # The reconciled source total and the exact caption remain in the proof.
    for _,_,record in result:
        record['period_reconciliation']={**record['period_reconciliation'],
            'reported_caption':caption,'caption_line':caption_lines.get(caption)}
    return result
