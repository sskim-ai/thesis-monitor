"""Common book value from the current verified DART filing and its CFS API balance."""
from bisect import bisect_right
from decimal import Decimal
import re

from app.services.dart_business_report import _ATTR, _cover, plain
from app.services.unified_snapshot_contract import digest

_CFS = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
_ORDINARY = '_ifrs-full_ClassesOfShareCapitalAxis_ifrs-full_OrdinarySharesMember'
_AXIS = '_ifrs-full_ComponentsOfEquityAxis_'
_PARENT = 'ifrs-full_EquityAttributableToOwnersOfParentMember'
_NCI = 'ifrs-full_NoncontrollingInterestsMember'
_HYBRID = 'dart_HybridBondsMember'
_CAPITAL = 'ifrs-full_IssuedCapitalMember'
_COMPONENTS = {
    _CAPITAL, 'dart_CapitalSurplusMember', 'ifrs-full_SharePremiumMember',
    'dart_ElementsOfOtherStockholdersEquityMember', 'dart_CapitalAdjustmentsMember',
    'dart_OtherComprehensiveIncomeLossAccumulatedAmountMember', 'ifrs-full_AccumulatedOtherComprehensiveIncomeMember',
    'ifrs-full_RetainedEarningsMember', 'ifrs-full_TreasurySharesMember', _HYBRID,
}
_ROW = re.compile(r'<TR\b[^<>]*>(.*?)</TR>', re.S)
_CELL = re.compile(r'<T[EDU]\b([^<>]*)>(.*?)</T[EDU]>', re.S)
_GROUP = re.compile(r'<TABLE-GROUP\b[^<>]*\bACLASS="(TOT_STK|VOT_STK|\{XBRL\}EF_C)"[^<>]*>.*?</TABLE-GROUP>', re.S)
_NUMBER = re.compile(r'(?:-?(?:\d+|\d{1,3}(?:,\d{3})+)|\((?:\d+|\d{1,3}(?:,\d{3})+)\))')
_SCALE = {'원': 1, '천원': 1_000, '백만원': 1_000_000}
_UNIT = re.compile(r'\(단위\s*[:：]\s*(백만원|천원|원)\s*\)')
_SHARES = re.compile(r'\(단위\s*[:：]\s*주\s*\)')
_NOTE_KEYS = {
    'ifrs-full_NumberOfSharesIssued', 'ifrs-full_NumberOfSharesOutstanding',
    'ifrs-full_SharesInEntityHeldByEntityOrByItsSubsidiariesOrAssociates', 'ifrs-full_IssuedCapital',
    'dart_IssuedCapitalOfCommonStock', 'dart_IssuedCapitalOfPreferredStock',
    'dart_HybridBonds', 'dart_ConsiderationConversionRightsCapitalSurplus',
}
_NOTE_CELL = re.compile(r'<TE\b(?=[^<>]*\bACODE="(?:' + '|'.join(map(re.escape, sorted(_NOTE_KEYS))) +
    r')")([^<>]*)>([\d,().\-\s]+)</TE>')


def _number(text, *, dash_zero=False):
    value = text.strip()
    if dash_zero and value == '-':
        return 0  # Only an explicit placeholder in a complete statutory count row.
    if not _NUMBER.fullmatch(value):
        return None
    return int(value.replace(',', '').replace('(', '-').replace(')', ''))


def _cells(row, offset, line):
    for column, m in enumerate(_CELL.finditer(row), 1):
        a = dict(_ATTR.findall(m[1]))
        yield a, dict(text=plain(m[2]), line=line(offset+m.start()), column=column,
                      concept=a.get('ACODE') or a.get('AUNIT'), context=a.get('ACONTEXT'))


def _equity(group, start, ctx, end, line):
    """The closing CFS SCE row itemizes owners' components separately from NCI."""
    closed = []
    for row in _ROW.finditer(group):
        if ctx not in row[0] or 'ACODE="ifrs-full_Equity"' not in row[0]:
            continue
        cells = list(_cells(row[1], start + row.start(1), line))
        if not cells or end.replace('-', '.') not in cells[0][1]['text'].replace(' ', ''):
            continue
        header = group[:row.start()].split('BORDER="1"', 1)[0]
        units = _UNIT.findall(plain(header))
        if len(units) != 1:
            continue
        unit = units[0]
        reported = {}
        for attrs, cell in cells[1:]:
            c = attrs.get('ACONTEXT', '')
            # Blank/foreign/missing dimensions must not silently drop a component.
            if (attrs.get('ACODE') != 'ifrs-full_Equity' or not c.startswith(ctx)
                    or c[len(ctx):] and not c[len(ctx):].startswith(_AXIS)
                    or attrs.get('ANEGATED', 'N') != 'N'):
                break
            member = c[len(ctx):].removeprefix(_AXIS)
            number = _number(cell['text'])
            if member in reported or number is None:
                break
            reported[member] = dict(cell, value=number*_SCALE[unit], unit=unit, scale=_SCALE[unit],
                                    row=cells[0][1]['text'], table='EF_C')
        else:
            if {_PARENT, _NCI, '', _CAPITAL, 'ifrs-full_RetainedEarningsMember'} <= reported.keys():
                pieces = {k:v for k,v in reported.items() if k not in (_PARENT, _NCI, '')}
                if (set(pieces) <= _COMPONENTS
                        and sum(v['value'] for v in pieces.values()) == reported[_PARENT]['value']
                        and reported[_PARENT]['value'] + reported[_NCI]['value'] == reported['']['value']):
                    closed.append(reported)
    return closed


def _statutory(group, offset, kind, end, line):
    rows = [list(_cells(row[1], offset+row.start(1), line)) for row in _ROW.finditer(group)]
    by_code = {}
    for row in rows:
        for a, cell in row:
            by_code.setdefault(cell['concept'], []).append((a, cell))
    dates = by_code.get('BASE_DT', ())
    if (len(dates) != 1 or dates[0][0].get('AUNITVALUE') != end.replace('-', '')
            or not any('단위:주' in c['text'].replace(' ', '') for r in rows for _,c in r)):
        return None
    if kind == 'TOT_STK':
        classes = [c['text'] for _,c in by_code.get('STK_KND_TOT', ())]
        if classes.count('보통주') != 1:
            return None
        counts = {}
        for key, name in [('ISU_STK3','issued'),('TRS_STK','treasury'),('FLT_STK','outstanding')]:
            values = [c for _,c in by_code.get(key, ())]
            total = [c for _,c in by_code.get('SUM_'+key, ())]
            if len(values) != len(classes) or len(total) != 1:
                return None
            nums = [_number(c['text'], dash_zero=True) for c in values]
            aggregate = _number(total[0]['text'], dash_zero=True)
            if any(n is None or n < 0 for n in nums) or sum(nums) != aggregate:
                return None
            i = classes.index('보통주')
            if nums[i] != aggregate:
                return {'reason':'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY'}
            counts[name] = dict(values[i], value=nums[i], table=kind, unit='주', scale=1)
        if counts['issued']['value'] - counts['treasury']['value'] == counts['outstanding']['value'] > 0:
            return counts
        return {'reason':'INCONSISTENT_REPORTED_END_SHARE_COUNTS'}
    # Voting totals by themselves are not share counts for BPS. Use the issued
    # common population and only independently identified treasury exclusions.
    values = {}
    for key, note in [('ISU','VOT_NOTE'),('ISN','VOT_NOTE1'),('ISQ','VOT_NOTE2'),
                      ('ISJ','VOT_NOTE3'),('ISB','VOT_NOTE4'),('ISH','VOT_NOTE5')]:
        kinds, counts, notes = [by_code.get(k, ()) for k in (key+'_STK_KND',key+'_STK',note)]
        if not kinds or len(kinds) != len(counts) or len(kinds) != len(notes):
            return None
        section = []
        for (_, k), (_, c), (_, n) in zip(kinds, counts, notes):
            value = _number(c['text'], dash_zero=True)
            if value is None or value < 0:
                return None
            if value and k['text'] != '보통주':
                return {'reason':'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY'}
            if value and key=='ISN' and n['text'].strip() != '자기주식':
                return None
            section.append(dict(c, value=value, share_class=k['text'], note=n['text'], table=kind, unit='주', scale=1))
        values[key] = section
    if any(sum(r['value'] for r in values[k]) for k in ('ISQ','ISJ','ISB')):
        return None
    common = [r for r in values['ISU'] if r['share_class']=='보통주']
    vote = [r for r in values['ISH'] if r['share_class']=='보통주']
    if len(common) != 1 or len(vote) != 1:
        return None
    treasury = sum(r['value'] for r in values['ISN'])
    if common[0]['value'] - treasury != vote[0]['value'] or vote[0]['value'] <= 0:
        return {'reason':'INCONSISTENT_REPORTED_END_SHARE_COUNTS'}
    return dict(issued=common[0], treasury=dict(value=treasury, rows=values['ISN']),
                outstanding=dict(value=vote[0]['value'], derivation='ISSUED_LESS_TREASURY',
                                 voting_reconciliation=vote[0]))


def _notes(doc, ctx, line):
    notes = []
    for m in _NOTE_CELL.finditer(doc):
        a = dict(_ATTR.findall(m[1]))
        context = a.get('ACONTEXT', '')
        if not (context == ctx or context.startswith(ctx+'_')) or a.get('ANEGATED','N') != 'N':
            continue
        number = _number(m[2])
        if number is None:
            continue
        row_start = doc.rfind('<TR', 0, m.start())
        first = _CELL.search(doc, row_start, m.start())
        label = plain(first[2]) if first else ''
        table = doc.rfind('<TABLE ',0,m.start())
        header_end = doc.rfind('</TABLE>',0,table)
        header_start = doc.rfind('<TABLE ',0,header_end)
        caption = doc[header_start:header_end]
        contiguous = (header_start >= 0 and not doc[header_end+8:table].strip()
                      and re.match(r'<TABLE\b[^<>]*\bBORDER="0"', caption)
                      and 'ACONTEXT=' not in caption and 'ACODE=' not in caption
                      and doc.rfind('<TABLE-GROUP ',0,header_start) > doc.rfind('</TABLE-GROUP>',0,header_start))
        units = _UNIT.findall(plain(caption)) if contiguous else []
        unit = '주' if _SHARES.search(label) else (units[0] if len(units)==1 else None)
        notes.append(dict(concept=a['ACODE'], context=context, text=m[2].strip(), row=label, unit=unit,
                          scale=_SCALE.get(unit,1) if unit else None, value=number,
                          table_line=line(table), line=line(m.start())))
    return notes


def common_book_basis(xml, source, rows):
    """Read only the caller's verified current XML/API artifacts; never infer a class from a ticker."""
    observed = []
    def reject(reason):
        return dict(qualified=False, observations=observed, reasons=[reason])

    try:
        doc = xml.decode('utf-8-sig')
        _, end, _ = _cover(doc, source['corp_code'], source['report_code'])
    except (KeyError, ValueError, UnicodeError):
        return reject('CURRENT_DART_REPORT_OR_VERIFIED_COVER_MISSING')
    suffix = {'11011':'(?:FY|Y)','11012':'HA','11013':'FQA','11014':'TQA'}[source['report_code']]
    forms = re.findall(r'ACONTEXT="(CFY'+end[:4]+'e'+suffix+re.escape(_CFS)+r')"',doc)
    if not forms or len(set(forms)) != 1:
        return reject('CFS_CURRENT_END_INSTANT_UNRESOLVED')
    ctx = forms[0]
    newlines = [m.start() for m in re.finditer('\n', doc)]
    def line(pos):
        return bisect_right(newlines,pos)+1

    equities, stocks = [], []
    for group in _GROUP.finditer(doc):
        if group[1] == '{XBRL}EF_C':
            equities.extend(_equity(group[0],group.start(),ctx,end,line))
        elif (counts := _statutory(group[0],group.start(),group[1],end,line)):
            stocks.append(counts)
    notes = _notes(doc,ctx,line)
    other_classes = [c for c in notes if c['value'] > 0 and (c['concept']=='dart_IssuedCapitalOfPreferredStock'
                     or (c['context'].startswith(ctx+'_ifrs-full_ClassesOfShareCapitalAxis_')
                         and c['context'] != ctx+_ORDINARY and c['concept'] in
                         ('ifrs-full_NumberOfSharesIssued','ifrs-full_NumberOfSharesOutstanding','ifrs-full_IssuedCapital')))]
    if other_classes:
        observed.append(other_classes[0])
        return reject('MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY')
    for s in stocks:
        if s.get('reason'):
            return reject(s['reason'])
    if len(equities) != 1:
        return reject('PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED')
    equity = equities[0]
    parent = equity[_PARENT]
    hybrid = equity.get(_HYBRID,{}).get('value',0)
    hybrid_rows = [c for c in notes if c['concept']=='dart_HybridBonds' and c['value'] != 0]
    if hybrid < 0:
        return reject('OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED')
    if hybrid_rows:
        # A subgroup hybrid can belong entirely to NCI. Its instrument rows and
        # aggregate must reconcile within the same financial note and unit.
        for table in {c['table_line'] for c in hybrid_rows}:
            here = [c for c in hybrid_rows if c['table_line']==table]
            totals = [c for c in here if c['context']==ctx]
            nci = [c for c in here if 'Noncontrolling' in c['context'] or 'NonControlling' in c['context']]
            if (len(totals)==1 and totals[0]['unit'] in _SCALE and
                    (len(here)==1 and totals[0]['value']*totals[0]['scale']==hybrid
                     or len(nci)==len(here)-1 and nci and all(c['unit']==totals[0]['unit'] and c['value']>0 for c in nci)
                     and sum(c['value'] for c in nci)==totals[0]['value'])):
                continue
            observed.append(here[0])
            return reject('OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED')
    conversion = [n for n in notes if n['concept']=='dart_ConsiderationConversionRightsCapitalSurplus' and n['value']]
    if conversion:
        observed.append(conversion[0])
        return reject('OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED')
    if not stocks:
        cap = [n for n in notes if n['context']==ctx+_ORDINARY and n['concept'] in
               ('ifrs-full_IssuedCapital','dart_IssuedCapitalOfCommonStock') and n['unit'] in _SCALE
               and n['value']*n['scale']==equity[_CAPITAL]['value'] > 0]
        issued = [n for n in notes if n['concept']=='ifrs-full_NumberOfSharesIssued' and n['context']==ctx+_ORDINARY
                  and n['unit']=='주' and re.fullmatch(r'(?:보통주\s*)?발행주식수\s*\(단위\s*[:：]\s*주\s*\)',n['row'])]
        own = [n for n in notes if n['concept']=='ifrs-full_SharesInEntityHeldByEntityOrByItsSubsidiariesOrAssociates'
               and n['unit']=='주' and re.fullmatch(r'(?:기말\s*)?자기주식수\s*\(단위\s*[:：]\s*주\s*\)',n['row'])
               and (n['context']==ctx+_ORDINARY or 'TreasurySharesMember' in n['context'])]
        if not cap or not issued or not own:
            observed.extend((issued or [])[:1])
            return reject('END_COMMON_ISSUED_AND_TREASURY_OR_CLASS_CAPITAL_UNRESOLVED')
        if len({n['value'] for n in issued})!=1 or len({n['value'] for n in own})!=1:
            return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
        total = issued[0]['value']-own[0]['value']
        if total <= 0 or own[0]['value'] < 0:
            return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
        stocks.append(dict(issued=issued[0],treasury=own[0],ordinary_capital=cap[0],
                           outstanding=dict(value=total,derivation='ISSUED_LESS_TREASURY')))
    if len({(s['issued']['value'],s['treasury']['value'],s['outstanding']['value']) for s in stocks})!=1:
        return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
    chosen = stocks[0]
    # Require the written row meaning as well as its tag. Dividend populations
    # and beginning-of-period counts are sometimes tagged as outstanding/issued.
    for n in notes:
        if n['context'] != ctx+_ORDINARY or n['unit'] != '주':
            continue
        labels = {
            'ifrs-full_NumberOfSharesOutstanding': ('outstanding', r'(?:기말)?(?:보통주)?유통(?:보통)?주식수'),
            'ifrs-full_NumberOfSharesIssued': ('issued', r'(?:기말|총)?(?:보통주)?발행(?:보통)?주식수'),
            'ifrs-full_SharesInEntityHeldByEntityOrByItsSubsidiariesOrAssociates': ('treasury', r'(?:기말)?자기주식수'),
        }
        if n['concept'] in labels:
            key, pattern = labels[n['concept']]
            label = _SHARES.sub('',n['row']).replace(' ','')
            if re.fullmatch(pattern, label) and n['value'] != chosen[key]['value']:
                observed.append(n)
                return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
    matches = []
    for row in rows:
        raw = row.get('source_occurrence',{})
        fc = row.get('filing_context',{})
        if (row.get('metric')=='owners_parent_equity' and raw.get('currency')=='KRW'
                and raw.get('corp_code')==source['corp_code'] and raw.get('rcept_no')==source['receipt_no']
                and raw.get('reprt_code')==source['report_code'] and raw.get('fs_div') in (None,'','CFS')
                and (raw.get('sj_div')=='BS' and raw.get('account_id')=='ifrs-full_EquityAttributableToOwnersOfParent'
                     or raw.get('sj_div')=='SCE' and raw.get('account_id')=='ifrs-full_Equity'
                     and raw.get('account_detail')=='자본의 구성요소 [도메인]|지배기업의 소유주에게 귀속되는 지분 [구성요소]')
                and fc.get('period_end')==end and fc.get('statement_basis')=='CFS' and fc.get('role')=='current'
                and fc.get('publication_date')==source['filing_date'] and fc.get('period_type')=='INSTANT'):
            matches.append(row)
    if not matches or any(_number(str(r['source_occurrence'].get('thstrm_amount'))) != parent['value'] for r in matches):
        observed.append(parent)
        return reject('COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED')
    # A BS occurrence suffices when both official statements report the same balance.
    chosen_api = min(matches,key=lambda r:r['source_occurrence']['sj_div']!='BS')
    occurrence = 'valuation-occurrence:'+digest(chosen_api)
    common = parent['value'] - hybrid
    bps = Decimal(common)/Decimal(chosen['outstanding']['value'])
    return dict(qualified=True, method='DART_COMMON_PARENT_EQUITY_OVER_END_OUTSTANDING', value=float(bps),
                currency='KRW', period_start=end, period_end=end, publication_date=source['filing_date'],
                evidence_refs=[source['xml_sha256'],chosen_api['raw_sha256'],occurrence], occurrence_ids=[occurrence],
                observations=observed, reasons=[], operands=dict(common_equity_krw=common,
                    parent_equity=parent, hybrid_deduction_krw=hybrid, closing_components=equity, shares=chosen,
                    api_artifact_sha256=chosen_api['raw_sha256'], api_row=chosen_api['source_row_ordinal'],
                    api_column='thstrm_amount', xml_member=source.get('xml_name'), bps_unrounded=str(bps)))
