"""Common book value from the current verified DART filing and its CFS API balance."""
from bisect import bisect_right
from decimal import Decimal
import re

from app.services.dart_business_report import _ATTR, _cover, plain
from app.services.unified_snapshot_contract import digest

_CFS = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
_CLASSES = '_ifrs-full_ClassesOfShareCapitalAxis_'
_ORDINARY = _CLASSES + 'ifrs-full_OrdinarySharesMember'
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
    'ifrs-full_AdditionalPaidinCapitalMember', 'ifrs-full_MiscellaneousOtherReservesMember',
    'dart_GainsSaleTreasuryStockMember',
    ('ifrs-full_AmountRecognisedInOtherComprehensiveIncomeAndAccumulatedInEquity'
     'RelatingToNoncurrentAssetsOrDisposalGroupsHeldForSaleMember'),
}
_OVERLAPPING_COMPONENTS = (
    {'dart_CapitalSurplusMember', 'ifrs-full_SharePremiumMember'},
    {'dart_OtherComprehensiveIncomeLossAccumulatedAmountMember',
     'ifrs-full_AccumulatedOtherComprehensiveIncomeMember'},
    {'ifrs-full_AdditionalPaidinCapitalMember', 'ifrs-full_SharePremiumMember'},
    {'ifrs-full_AdditionalPaidinCapitalMember', 'ifrs-full_MiscellaneousOtherReservesMember'},
    {'ifrs-full_AdditionalPaidinCapitalMember', 'dart_GainsSaleTreasuryStockMember'},
)
_EQUITY_ROW_UNAVAILABLE = 'PARENT_CLOSING_EQUITY_ROW_UNAVAILABLE'
_EQUITY_UNRECONCILED = 'PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED'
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
    'dart_HybridBonds', 'dart_ConsiderationConversionRightsCapitalSurplus', 'ifrs-full_Equity',
    'ifrs-full_EquityAttributableToOwnersOfParent',
    'ifrs-full_NoncontrollingInterests',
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


def _header_cells(group, start, width, line):
    """Resolve one complete rectangular header without flattening its spans."""
    heads = list(re.finditer(r'<THEAD\b[^<>]*>(.*?)</THEAD>', group, re.S))
    if len(heads) != 1:
        return None
    head = heads[0]
    rows = list(_ROW.finditer(head[1]))
    if not rows or len(rows) > 16 or not 1 < width <= 64:
        return None
    grid, resolved = {}, []
    cells = re.compile(r'<T([HD])\b([^<>]*)>(.*?)</T\1>', re.S)
    for ri, row in enumerate(rows):
        ci = 0
        for cell in cells.finditer(row[1]):
            while (ri, ci) in grid:
                ci += 1
            attrs = dict(_ATTR.findall(cell[2]))
            try:
                rs = int(attrs.get('ROWSPAN', '1'))
                cs = int(attrs.get('COLSPAN', '1'))
            except ValueError:
                return None
            if rs < 1 or cs < 1 or ri + rs > len(rows) or ci + cs > width:
                return None
            label = plain(re.sub(r'<[^<>]*>', ' ', cell[3])).strip()
            normalized = re.sub(r'\s+', '', label).lower()
            resolved.append(dict(column=ci + 1, label=label, english=attrs.get('ENG', ''),
                row=ri, rowspan=rs, colspan=cs, leaf=ri + rs == len(rows),
                line=line(start + head.start(1) + row.start(1) + cell.start())))
            for rr in range(ri, ri + rs):
                for cc in range(ci, ci + cs):
                    if (rr, cc) in grid:
                        return None
                    grid[rr, cc] = normalized
            ci += cs
    if (len(grid) != len(rows) * width
            or any((ri, ci) not in grid for ri in range(len(rows)) for ci in range(width))):
        return None
    return resolved


def _blank_nci_column(group, start, width, line):
    """Locate an explicit blank NCI column; arithmetic must still prove its residual."""
    cells = _header_cells(group, start, width, line)
    if cells is None:
        return None
    matches = [c for c in cells if re.sub(r'\s+', '', c['label']).lower() in
               {'비지배지분', 'non-controllinginterests', 'noncontrollinginterests'}]
    if len(matches) != 1 or matches[0]['colspan'] != 1 or not matches[0]['leaf']:
        return None
    return matches[0]


def _component_leaves(pieces, group, start, width, line):
    """Exclude only explicitly headed, exactly reconciled SCE subtotals.

    A subtotal must be the last column of its own spanning header and carry
    that header's explicit "Total of" / "합계" label. No amount-based subset
    search, issuer-name alias, or unlabelled same-value deduplication is used.
    """
    headers = _header_cells(group, start, width, line)
    if headers is None:
        return pieces, []
    normalize = lambda text: re.sub(r'\s+', '', text).casefold()
    columns = {v['column']: k for k, v in pieces.items()}
    leaves, proofs = dict(pieces), []
    for head in sorted((h for h in headers if h['colspan'] > 1), key=lambda h: h['colspan']):
        left, right = head['column'], head['column'] + head['colspan'] - 1
        totals = [h for h in headers if h['leaf'] and h['colspan'] == 1
                  and h['column'] == right and h['row'] > head['row']
                  and ((head['english'] and normalize(h['english']) == 'totalof' + normalize(head['english']))
                       or (normalize(head['label']) and
                           normalize(h['label']) == normalize(head['label']) + '합계'))]
        if not totals or any(c not in columns for c in range(left, right + 1)):
            continue
        if len(totals) != 1:
            return None, []
        member = columns[right]
        operands = [columns[c] for c in range(left, right) if columns[c] in leaves]
        if not operands or member not in leaves:
            return None, []
        subtotal = pieces[member]['value']
        if sum(pieces[k]['value'] for k in operands) != subtotal:
            return None, []
        proofs.append(dict(subtotal_member=member, subtotal_value=subtotal, members=operands,
                           group_header=head, total_header=totals[0]))
        del leaves[member]
    return leaves, proofs


def _equity(group, start, ctx, end, line, diagnostics=None):
    """The closing CFS SCE row itemizes owners' components separately from NCI."""
    closed = []
    for row in _ROW.finditer(group):
        if ctx not in row[0] or 'ACODE="ifrs-full_Equity"' not in row[0]:
            continue
        cells = list(_cells(row[1], start + row.start(1), line))
        if not cells or end.replace('-', '.') not in cells[0][1]['text'].replace(' ', ''):
            continue
        def reject(reason, **details):
            if diagnostics is not None:
                diagnostics.append(dict(table='EF_C', line=cells[0][1]['line'],
                    row=cells[0][1]['text'], reason=reason, **details))

        header = group[:row.start()].split('BORDER="1"', 1)[0]
        units = _UNIT.findall(plain(header))
        if len(units) != 1:
            reject(_EQUITY_UNRECONCILED)
            continue
        unit = units[0]
        reported, unreported_nci = {}, None
        for column, (attrs, cell) in enumerate(cells[1:], 2):
            c = attrs.get('ACONTEXT', '')
            if (attrs.get('ACODE') == 'ifrs-full_Equity' and not c
                    and not cell['text'].strip() and attrs.get('ANEGATED', 'N') == 'N'):
                # Header indices identify a body column only when every body
                # cell spans one column and one row. Do not flatten merged or
                # malformed body cells into a different NCI location.
                try:
                    single_cells = all(int(a.get(key, '1')) == 1
                                       for a, _ in cells for key in ('COLSPAN', 'ROWSPAN'))
                except ValueError:
                    single_cells = False
                if not single_cells:
                    break
                header = _blank_nci_column(group, start, len(cells), line)
                if not header or header['column'] != column or unreported_nci is not None:
                    break
                unreported_nci = dict(cell, header=header)
                continue
            # Blank/foreign/missing dimensions must not silently drop a component.
            if (attrs.get('ACODE') != 'ifrs-full_Equity' or not c.startswith(ctx)
                    or c[len(ctx):] and not c[len(ctx):].startswith(_AXIS)
                    or attrs.get('ANEGATED', 'N') != 'N'):
                break
            member = c[len(ctx):].removeprefix(_AXIS)
            number = _number(cell['text'])
            if member in reported:
                reject('PARENT_CLOSING_EQUITY_COMPONENTS_OVERLAP', members=[member])
                break
            if number is None:
                break
            reported[member] = dict(cell, value=number*_SCALE[unit], unit=unit, scale=_SCALE[unit],
                                    row=cells[0][1]['text'], table='EF_C')
        else:
            pieces = {k: v for k, v in reported.items() if k not in (_PARENT, _NCI, '')}
            unknown = sorted(pieces.keys() - _COMPONENTS)
            if unknown:
                reject('PARENT_CLOSING_EQUITY_COMPONENT_UNSUPPORTED', members=unknown)
                continue
            pieces, subtotal_proofs = _component_leaves(pieces, group, start, len(cells), line)
            if pieces is None:
                reject('PARENT_CLOSING_EQUITY_SUBTOTAL_NOT_RECONCILED')
                continue
            if subtotal_proofs:
                try:
                    single_cells = all(int(a.get(key, '1')) == 1
                                       for a, _ in cells for key in ('COLSPAN', 'ROWSPAN'))
                except ValueError:
                    single_cells = False
                if not single_cells:
                    reject('PARENT_CLOSING_EQUITY_SUBTOTAL_NOT_RECONCILED')
                    continue
            overlapping = next((pair for pair in _OVERLAPPING_COMPONENTS if pair <= pieces.keys()), None)
            if overlapping:
                reject('PARENT_CLOSING_EQUITY_COMPONENTS_OVERLAP', members=sorted(overlapping))
                continue
            if not {_PARENT, '', _CAPITAL, 'ifrs-full_RetainedEarningsMember'} <= reported.keys():
                reject(_EQUITY_UNRECONCILED)
                continue
            component_sum = sum(v['value'] for v in pieces.values())
            parent, total = reported[_PARENT]['value'], reported['']['value']
            for proof in subtotal_proofs:
                reported[proof['subtotal_member']]['component_role'] = 'RECONCILED_SUBTOTAL'
                reported[proof['subtotal_member']]['subtotal_reconciliation'] = proof
            if unreported_nci is not None:
                if _NCI in reported or component_sum != parent or total != parent:
                    reject(_EQUITY_UNRECONCILED, component_sum_krw=component_sum,
                           parent_krw=parent, total_krw=total)
                    continue
                reported[_NCI] = dict(unreported_nci, value=0, unit=unit, scale=_SCALE[unit],
                    row=cells[0][1]['text'], table='EF_C', reported_value=None,
                    derivation='ZERO_RESIDUAL_FROM_REPORTED_TOTAL_AND_RECONCILED_PARENT',
                    operands=dict(total_krw=reported['']['value'], parent_krw=reported[_PARENT]['value']))
            elif _NCI not in reported and component_sum == parent == total:
                # Some complete statements omit the NCI column entirely. The
                # separately reported parent amount remains the numerator; zero
                # below describes only the exact reported total-minus-parent
                # residual and is not an assertion that a missing fact was zero.
                reported[_NCI] = dict(value=0, unit=unit, scale=_SCALE[unit],
                    row=cells[0][1]['text'], table='EF_C', reported_value=None,
                    derivation='ZERO_RESIDUAL_WITHOUT_SEPARATE_NCI_COLUMN',
                    operands=dict(total_krw=total, parent_krw=parent))
            if _NCI in reported and component_sum == parent and parent + reported[_NCI]['value'] == total:
                closed.append(reported)
            else:
                reject(_EQUITY_UNRECONCILED, component_sum_krw=component_sum,
                       parent_krw=parent, total_krw=total)
            continue
        if diagnostics is not None and not any(d['line'] == cells[0][1]['line'] for d in diagnostics):
            reject(_EQUITY_UNRECONCILED)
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
        multiple_classes = False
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
            multiple_classes |= nums[i] != aggregate
            counts[name] = dict(values[i], value=nums[i], table=kind, unit='주', scale=1)
        if counts['issued']['value'] - counts['treasury']['value'] == counts['outstanding']['value'] > 0:
            return dict(counts, multiple_classes=True) if multiple_classes else counts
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


def _allocated_common_equity(notes, ctx, parent):
    """Reconcile reported owner equity by share class in one closing CFS table."""
    groups = {}
    for row in notes:
        root = ctx if row['concept'] == 'ifrs-full_EquityAttributableToOwnersOfParent' else ctx + _AXIS + _PARENT
        if (row['concept'] not in {'ifrs-full_EquityAttributableToOwnersOfParent', 'ifrs-full_Equity'}
                or row['unit'] not in _SCALE or not row['context'].startswith(root + _CLASSES)):
            continue
        klass = row['context'].removeprefix(root + _CLASSES)
        if not re.fullmatch(r'[A-Za-z0-9-]+_[A-Za-z0-9-]+Member', klass):
            continue
        groups.setdefault((row['table_line'], row['concept']), {}).setdefault(klass, []).append(row)
    totals = []
    for classes in groups.values():
        if (len(classes) < 2 or _ORDINARY.removeprefix(_CLASSES) not in classes
                or any(len(group) != 1 for group in classes.values())):
            continue
        amounts = [group[0] for group in classes.values()]
        if sum(row['value'] * row['scale'] for row in amounts) == parent:
            ordinary = classes[_ORDINARY.removeprefix(_CLASSES)][0]
            totals.append((ordinary['value'] * ordinary['scale'], amounts))
    return totals[0] if totals and len({value for value, _ in totals}) == 1 else None


_END_LABELS = {
    'ifrs-full_NumberOfSharesOutstanding': ('outstanding', r'(?:기말)?(?:보통주)?유통(?:보통)?주식수'),
    'ifrs-full_NumberOfSharesIssued': ('issued', r'(?:기말|총)?(?:보통주)?발행(?:보통)?주식수'),
    'ifrs-full_SharesInEntityHeldByEntityOrByItsSubsidiariesOrAssociates': ('treasury', r'(?:기말)?자기주식수'),
}


def _end_count_cell(row, ctx):
    if row['context'] != ctx+_ORDINARY or row['unit'] != '주' or row['concept'] not in _END_LABELS:
        return None
    key, pattern = _END_LABELS[row['concept']]
    label = _SHARES.sub('',row['row']).replace(' ','')
    return key if re.fullmatch(pattern, label) else None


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
    suffix = {'11011':'(?:FY|Y)','11012':'(?:HYA|HA)','11013':'FQA','11014':'TQA'}[source['report_code']]
    forms = re.findall(r'ACONTEXT="(CFY'+end[:4]+'e'+suffix+re.escape(_CFS)+r')"',doc)
    if not forms or len(set(forms)) != 1:
        return reject('CFS_CURRENT_END_INSTANT_UNRESOLVED')
    ctx = forms[0]
    newlines = [m.start() for m in re.finditer('\n', doc)]
    def line(pos):
        return bisect_right(newlines,pos)+1

    equities, stocks, equity_diagnostics = [], [], []
    for group in _GROUP.finditer(doc):
        if group[1] == '{XBRL}EF_C':
            equities.extend(_equity(group[0],group.start(),ctx,end,line,equity_diagnostics))
        elif (counts := _statutory(group[0],group.start(),group[1],end,line)):
            stocks.append(counts)
    notes = _notes(doc,ctx,line)
    other_classes = [c for c in notes if c['value'] > 0 and (c['concept']=='dart_IssuedCapitalOfPreferredStock'
                     or (c['context'].startswith(ctx+'_ifrs-full_ClassesOfShareCapitalAxis_')
                         and c['context'] != ctx+_ORDINARY and c['concept'] in
                         ('ifrs-full_NumberOfSharesIssued','ifrs-full_NumberOfSharesOutstanding','ifrs-full_IssuedCapital')))]
    if len(equities) != 1:
        observed.extend(equity_diagnostics)
        if not equities:
            reasons = list(dict.fromkeys(d['reason'] for d in equity_diagnostics))
            return dict(qualified=False, observations=observed, reasons=reasons or [_EQUITY_ROW_UNAVAILABLE])
        return reject(_EQUITY_UNRECONCILED)
    equity = equities[0]
    parent = equity[_PARENT]
    if equity.get(_NCI, {}).get('derivation') and any(
            n['value'] != 0 and (n['concept'] == 'ifrs-full_NoncontrollingInterests' and n['context'] == ctx
                or n['concept'] == 'ifrs-full_Equity' and n['context'] == ctx + _AXIS + _NCI)
            for n in notes):
        return reject(_EQUITY_UNRECONCILED)
    class_required = bool(other_classes) or any(s.get('multiple_classes') for s in stocks)
    class_required |= any(s.get('reason') == 'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY'
                          for s in stocks)
    allocated = _allocated_common_equity(notes, ctx, parent['value']) if class_required else None
    if class_required and not allocated:
        observed.extend(other_classes[:1])
        return reject('MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY')
    for s in stocks:
        if s.get('reason') and s['reason'] != 'MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY':
            return reject(s['reason'])
    stocks = [s for s in stocks if not s.get('reason')]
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
    count_notes = {key: [n for n in notes if _end_count_cell(n, ctx)==key]
                   for key in ('issued','treasury','outstanding')}
    if conversion:
        observed.extend(conversion[:1])
        reasons = ['OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED']
        if not stocks and not (count_notes['outstanding'] or count_notes['issued'] and count_notes['treasury']):
            reasons.append('END_COMMON_OUTSTANDING_OR_ISSUED_LESS_TREASURY_UNRESOLVED')
        return dict(qualified=False, observations=observed, reasons=reasons)
    if not stocks and count_notes['outstanding']:
        if any(len({r['value'] for r in vals}) > 1 for vals in count_notes.values()):
            return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
        explicit = {key: vals[0] for key, vals in count_notes.items() if vals}
        shares = explicit['outstanding']['value']
        if (shares <= 0 or 'issued' in explicit and explicit['issued']['value'] < shares
                or {'issued','treasury'} <= explicit.keys()
                and explicit['issued']['value']-explicit['treasury']['value'] != shares):
            return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
        if allocated or any(n['context']==ctx+_ORDINARY and n['concept'] in
                ('ifrs-full_IssuedCapital','dart_IssuedCapitalOfCommonStock') and n['unit'] in _SCALE
                and n['value']*n['scale']==equity[_CAPITAL]['value'] > 0 for n in notes):
            stocks.append(explicit)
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
    if any(len({s[key]['value'] for s in stocks if key in s}) > 1 for key in ('issued', 'treasury', 'outstanding')):
        return reject('INCONSISTENT_REPORTED_END_SHARE_COUNTS')
    chosen = stocks[0]
    # Require the written row meaning as well as its tag. Dividend populations
    # and beginning-of-period counts are sometimes tagged as outstanding/issued.
    for key, counts in count_notes.items():
        if key in chosen and any(n['value'] != chosen[key]['value'] for n in counts):
            observed.extend(counts[:1])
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
    if allocated and hybrid:
        return reject('OTHER_EQUITY_CLAIM_ALLOCATION_UNRESOLVED')
    common = allocated[0] if allocated else parent['value'] - hybrid
    bps = Decimal(common)/Decimal(chosen['outstanding']['value'])
    return dict(qualified=True, method='DART_COMMON_PARENT_EQUITY_OVER_END_OUTSTANDING', value=float(bps),
                currency='KRW', period_start=end, period_end=end, publication_date=source['filing_date'],
                evidence_refs=[source['xml_sha256'],chosen_api['raw_sha256'],occurrence], occurrence_ids=[occurrence],
                observations=observed, reasons=[], operands=dict(common_equity_krw=common,
                    parent_equity=parent, hybrid_deduction_krw=hybrid, closing_components=equity, shares=chosen,
                    api_artifact_sha256=chosen_api['raw_sha256'], api_row=chosen_api['source_row_ordinal'],
                    api_column='thstrm_amount', xml_member=source.get('xml_name'), bps_unrounded=str(bps),
                    **({'reported_class_allocations': allocated[1]} if allocated else {})))
