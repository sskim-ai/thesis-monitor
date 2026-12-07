"""Compact, source-bound comparative DART note groups.

New production source builds only. Existing archived observations, numeric
registries, and valuation permissions do not change. A whole table group is
one context reference; the member amounts are not independent signals.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re

from app.services.dart_business_tables import _header_rows, _numeric, _unit, compact
from app.services.unified_snapshot_contract import encoded

VERSION = 'DART_COMPARATIVE_BUSINESS_V1'
_CFS = '_ifrs-full_ConsolidatedAndSeparateFinancialStatementsAxis_ifrs-full_ConsolidatedMember'
_CTX = re.compile(r'([CP])FY(\d{4})d(TQQ|TQA|HYQ|HYA|HQ|HA|FQ|FQA|FY|Y)' + re.escape(_CFS) + r'(.*)$')
_SEGMENTS = '_ifrs-full_SegmentsAxis_'
_CONSOL = '_ifrs-full_SegmentConsolidationItemsAxis_'
_SUBTOTAL = _CONSOL + 'ifrs-full_OperatingSegmentsMember'
_ADJUSTMENTS = {
    _CONSOL + 'ifrs-full_EliminationOfIntersegmentAmountsMember',
    _CONSOL + 'ifrs-full_MaterialReconcilingItemsMember',
}
_OTHER = _SEGMENTS + 'ifrs-full_AllOtherSegmentsMember'
_NOTE_CASH = '_ifrs-full_CarryingAmountAccumulatedDepreciationAmortisationAndImpairmentAndGrossCarryingAmountAxis_dart_ReportedAmountMember'
# Exact concepts and observed statement meanings; continuing-operations income
# is deliberately NOT relabelled operating income (e.g. aerospace disclosures).
_SEGMENT_METRICS = {
    'ifrs-full_Revenue': 'revenue',
    'dart_OperatingIncomeLoss': 'operating_income',
    'ifrs-full_ProfitLossFromContinuingOperations': 'continuing_operations_profit',
    'ifrs-full_ProfitLoss': 'reported_segment_profit',
}
_CASH_METRICS = {
    'ifrs-full_CashFlowsFromUsedInOperations': 'cash_generated_from_operations',
    'ifrs-full_ProfitLoss': 'net_income',
    'ifrs-full_AdjustmentsForReconcileProfitLoss': 'profit_loss_adjustments',
    'dart_AdjustmentsForAssetsLiabilitiesOfOperatingActivities': 'working_capital_adjustments',
    'ifrs-full_AdjustmentsForDecreaseIncreaseInTradeAccountReceivable': 'trade_receivables_adjustment',
    'ifrs-full_AdjustmentsForDecreaseIncreaseInTradeReceivables': 'trade_receivables_adjustment',
    'ifrs-full_AdjustmentsForDecreaseIncreaseInInventories': 'inventory_adjustment',
    'ifrs-full_AdjustmentsForDecreaseIncreaseInContractAssets': 'contract_assets_adjustment',
    'ifrs-full_AdjustmentsForIncreaseDecreaseInContractLiabilities': 'contract_liabilities_adjustment',
    'ifrs-full_AdjustmentsForIncreaseDecreaseInTradeAccountPayable': 'trade_payables_adjustment',
    'ifrs-full_AdjustmentsForIncreaseDecreaseInTradePayables': 'trade_payables_adjustment',
    'dart_AdjustmentsForDecreaseIncreaseInAdvancePayments': 'advance_payments_adjustment',
    'dart_AdjustmentsForIncreaseDecreaseInAdvancesCustomers': 'customer_advances_adjustment',
    'ifrs-full_AdjustmentsForDepreciationExpense': 'depreciation_adjustment',
    'ifrs-full_AdjustmentsForAmortisationExpense': 'amortisation_adjustment',
    'ifrs-full_AdjustmentsForIncomeTaxExpense': 'tax_expense_adjustment',
    'ifrs-full_AdjustmentsForInterestExpense': 'interest_expense_adjustment',
    'dart_AdjustmentsForInterestExpenses': 'interest_expense_adjustment',
}
_CASH_REQUIRED = {'cash_generated_from_operations','net_income','profit_loss_adjustments','working_capital_adjustments'}
_LABELS = {
    'revenue': '매출(공시 부문 기준)', 'operating_income': '영업이익(손실)',
    'continuing_operations_profit': '계속영업이익(손실)', 'reported_segment_profit': '공시 부문이익(손실)',
    'cash_generated_from_operations': '영업으로부터 창출된 현금(CFO와 별도)',
    'net_income': '순이익', 'profit_loss_adjustments': '손익 조정항목',
    'working_capital_adjustments': '영업활동 자산·부채 변동 조정 합계',
    'trade_receivables_adjustment': '매출채권 변동 조정', 'inventory_adjustment': '재고 변동 조정',
    'contract_assets_adjustment': '계약자산 변동 조정', 'contract_liabilities_adjustment': '계약부채 변동 조정',
    'trade_payables_adjustment': '매입채무 변동 조정', 'advance_payments_adjustment': '선급금 변동 조정',
    'customer_advances_adjustment': '선수금 변동 조정', 'depreciation_adjustment': '감가상각 조정',
    'amortisation_adjustment': '무형자산상각 조정',
    'tax_expense_adjustment': '법인세비용 조정', 'interest_expense_adjustment': '이자비용 조정',
}
# Keep added model context bounded. Select whole groups, not incomplete halves.
_MAX_GROUP_BYTES = 18_000
_MAX_TOTAL_BYTES = 36_000
_MAX_MODEL_BYTES = 8_000


def comparison_periods(plan, filing, rows, raw_sha):
    """Same selected CFS API document, distinct measures and durations."""
    from app.services.dart_operating_quality import income_pairs, REVENUE
    concepts = {'revenue': REVENUE, 'operating_income': ('dart_operatingincomeloss',),
                'continuing_operations_profit': ('ifrs-full_profitlossfromcontinuingoperations',),
                'net_income': ('ifrs-full_profitloss',)}
    out = {}
    for cumulative in (False, True):
        for item in income_pairs(plan, filing, rows, concepts, cumulative=cumulative):
            lin = item['lineage']
            key = (item['metric'], item['role'], lin['amount_period_start'], lin['amount_period_end'])
            out[key] = dict(metric=key[0], role=key[1], start=key[2], end=key[3], value=item['value'],
                            concept=item['row']['account_id'], column=item['column'],
                            occurrence_id=lin['source_row_identity'], cfs_raw_sha256=raw_sha)
    return out


def _member(tail):
    if tail == '':
        return 'TOTAL'
    if tail == _SUBTOTAL:
        return 'SUBTOTAL'
    if tail in _ADJUSTMENTS:
        return 'ADJUSTMENT'
    if tail == _OTHER:
        return 'OTHER'
    for prefix in (_SUBTOTAL + _SEGMENTS, _SEGMENTS, _CONSOL):
        if tail.startswith(prefix):
            member = tail[len(prefix):]
            if re.fullmatch(r'(?:entity\d{8}|ifrs-full|dart)_[A-Za-z0-9-]+Member[A-Za-z0-9-]*', member):
                return 'SEGMENT'
    return None


def _period(cell, headers, caption, first, last, term):
    from app.services.dart_eps_evidence import _covered_period
    match = _CTX.fullmatch(cell.context)
    if not match:
        return None
    # Use the actual tagged duration; a heading which contradicts it withholds
    # the table. In particular "당분기" alone never means three months.
    prior = match[1] == 'P'
    if (prior and re.search(r'당(?:분기|반기|기)', caption)) or (not prior and re.search(r'전(?:분기|반기|기)', caption)):
        return None
    span = _covered_period(match, headers, date.fromisoformat(first), date.fromisoformat(last), term)
    if not span:
        return None
    return ('prior' if prior else 'current', span[0].isoformat(), span[1].isoformat(), match[4], match[0].split(_CFS,1)[0])


def _matching_proof(proofs, metric, period, amount, scale):
    proof = proofs.get((metric, *period[:3]))
    if proof and (Decimal(proof['value']) / Decimal(scale)).quantize(Decimal(1), rounding=ROUND_HALF_UP) == amount:
        return proof
    return None


def _caption(prior):
    labels = [s for s in prior if '단위' in s and len(s) <= 220]
    if len(labels) != 1:
        return None
    units = _unit(labels[0])
    if not units or units[0] != 'KRW':
        return None
    return labels[0], units[1]


def segment_candidates(grid, section, prior, first, last, term, proofs):
    """Read tagged column-oriented segment note. No ticker/layout overrides."""
    if not re.search(r'영업부문|사업부문|부문별|부문정보', compact(section)):
        return []
    caption = _caption(prior)
    n = _header_rows(grid)
    if not caption or not 0 < n < len(grid):
        return []
    unit, scale = caption
    columns = [list(dict.fromkeys(r[c].text for r in grid[:n] if r[c].text)) for c in range(len(grid[0]))]
    periods = defaultdict(list)
    for row in grid[n:]:
        # Only exact reported measures; no subtotal based on word similarity.
        for c, cell in enumerate(row):
            metric = _SEGMENT_METRICS.get(cell.fact)
            if not metric or not cell.context:
                continue
            label = {'revenue':r'매출액?|수익|영업수익', 'operating_income':r'영업이익(?:\(손실\))?|영업손익',
                     'continuing_operations_profit':r'계속영업이익(?:\(손실\))?|계속영업손익',
                     'reported_segment_profit':r'부문이익(?:\(손실\))?|부문손익'}[metric]
            if not re.fullmatch(label, compact(row[0].text)):
                continue
            p = _period(cell, columns[c], unit, first, last, term)
            if not p:
                continue
            member=p[3]; role = _member(member); val = _numeric(cell.text)
            nested = member.startswith(_SEGMENTS) and member.endswith(_SUBTOTAL)
            if nested and metric == 'reported_segment_profit':
                member=member[:-len(_SUBTOTAL)]
                role=_member(member)
            names = [x for x in columns[c] if compact(x) not in ('3개월','누적')]
            if (member.startswith(_SEGMENTS) and role=='SEGMENT' and names
                    and compact(names[-1])=='부문의합계합계' and len(names)>2):
                # Actual label of the same segment, not the terminal subtotal header.
                labels=[x for x in names if compact(x) not in ('부문','부문의합계','부문의합계합계','영업부문','내부매출액')]
                if labels: names=labels
            if nested and metric=='reported_segment_profit':
                labels=[x for x in names if compact(x) not in ('부문','부문의합계','부문의합계합계','영업부문','내부매출액')]
                if labels: names=labels
            if not role or type(val) is not int or not names or len(names[-1]) > 100:
                continue
            periods[p[:3]].append(dict(metric=metric, member=member, original_member=p[3], role=role, label=names[-1],
                value=val, line=cell.line, concept=cell.fact, duration_tag=p[4], column=c))
    out=[]
    for p, cells in periods.items():
        by_metric = defaultdict(list)
        for c in cells:
            by_metric[c['metric']].append(c)
        # Require independent CFS totals for each measure. Never substitute a
        # revenue proof for operating or continuing-operations profit.
        qualified={}
        deferred={}
        for metric, records in by_metric.items():
            if len({r['member'] for r in records}) != len(records):
                continue
            total = [r for r in records if r['role']=='TOTAL']
            if len(total)>1:
                continue
            components=[r for r in records if r['role'] in ('SEGMENT','OTHER')]
            adjustments=[r for r in records if r['role']=='ADJUSTMENT']
            subtotal=[r for r in records if r['role']=='SUBTOTAL']
            if not components or len(subtotal)>1:
                continue
            def reconciles(parts, target):
                return abs(sum(r['value'] for r in parts)-target) * 2 <= len(parts)+1
            if subtotal and not reconciles(components,subtotal[0]['value']):
                continue
            if total:
                proof=_matching_proof(proofs,metric,p,total[0]['value'],scale)
                if not proof:
                    if metric in ('continuing_operations_profit','reported_segment_profit'):
                        deferred[metric]=dict(rows=components+adjustments+total,proof=None,
                            reconciliation_state='REPORTED_MEASURE_NOT_RECONCILED_TO_CFS')
                    continue
                state=('COMPONENTS_RECONCILED_TO_CFS' if reconciles(components+adjustments,total[0]['value'])
                       else 'COMPONENTS_DO_NOT_RECONCILE')
            elif metric=='revenue' and not adjustments and not subtotal:
                # Plain members from a multi-axis external revenue table may
                # be compared only if their sum independently matches CFS revenue.
                proof=proofs.get((metric,*p))
                if not proof or not reconciles(components,Decimal(proof['value'])/scale):
                    continue
                state='MEMBERS_SUM_RECONCILED_TO_CFS'
            elif metric in ('continuing_operations_profit','reported_segment_profit'):
                deferred[metric]=dict(rows=components+adjustments,proof=None,
                    reconciliation_state='REPORTED_MEASURE_NOT_RECONCILED_TO_CFS')
                continue
            else:
                continue
            qualified[metric]=dict(rows=components+adjustments+total, proof=proof,reconciliation_state=state)
        # A separately named profit measure is context only, never operating
        # profit or net income. Bind to the same proven segment membership.
        if 'revenue' in qualified and qualified['revenue']['reconciliation_state']!='COMPONENTS_DO_NOT_RECONCILE':
            members={r['member'] for r in qualified['revenue']['rows'] if r['role'] in ('SEGMENT','OTHER')}
            for metric, group in deferred.items():
                if members=={r['member'] for r in group['rows'] if r['role'] in ('SEGMENT','OTHER')}:
                    qualified[metric]=group
        if qualified:
            out.append(dict(kind='SEGMENT',section=section,period=list(p),unit_label=unit,scale=scale,metrics=qualified))
    return out


def cash_candidates(grid, section, prior, first, last, term, proofs):
    """Signed note reconciliation; cash generated from operations is NOT CFO."""
    if not re.search(r'현금흐름', compact(section)):
        return []
    caption=_caption(prior)
    n=_header_rows(grid)
    if not caption or not 0<n<len(grid):
        return []
    unit,scale=caption
    groups=defaultdict(list)
    for row in grid[n:]:
        for c,cell in enumerate(row):
            metric=_CASH_METRICS.get(cell.fact)
            if metric is None:
                continue
            headers=list(dict.fromkeys(r[c].text for r in grid[:n] if r[c].text))
            p=_period(cell,headers,unit,first,last,term)
            v=_numeric(cell.text)
            if not p or p[3] not in ('',_NOTE_CASH) or type(v) is not int:
                continue
            label=' / '.join(dict.fromkeys(x.text for x in row[:c] if x.text and not x.fact))
            groups[p[:3]].append(dict(metric=metric,value=v,line=cell.line,concept=cell.fact,
                                        duration_tag=p[4],member=p[3],column=c,label=label[:160]))
    out=[]
    for p, records in groups.items():
        if len({r['metric'] for r in records})!=len(records):
            continue
        by={r['metric']:r for r in records}
        proof=proofs.get(('net_income',*p))
        if not proof or len(by)<2:
            continue
        if 'net_income' in by and not _matching_proof(proofs,'net_income',p,by['net_income']['value'],scale):
            continue
        state='PARTIAL_REPORTED_CASH_ADJUSTMENTS'
        if _CASH_REQUIRED<=set(by):
            state=('FULL_GENERATION_BRIDGE_RECONCILED' if
                abs(sum(by[m]['value'] for m in _CASH_REQUIRED-{'cash_generated_from_operations'})-by['cash_generated_from_operations']['value'])<=2
                else 'COMPONENTS_DO_NOT_RECONCILE')
        out.append(dict(kind='CASH',section=section,period=list(p),unit_label=unit,scale=scale,
                        metrics=by,net_income_proof=proof,reconciliation_state=state))
    return out


def paired_groups(candidates):
    """Complete matched duration groups, source-native values, not new claims."""
    grouped=defaultdict(list)
    for g in candidates:
        role,start,end=g['period']
        key=(g['kind'],g['section'],start[4:],end[4:],g['scale'])
        grouped[key].append(g)
    output=[]
    for (kind,section,_,__,scale), gs in grouped.items():
        by={role:[g for g in gs if g['period'][0]==role] for role in ('prior','current')}
        if kind=='SEGMENT':
            # A note can contain another revenue breakdown with the same
            # period (e.g. product or external-sales detail). Prefer the
            # unique group with a named profit measure and reconciled totals;
            # equally ranked competing tables are ambiguous, not additive.
            def strength(g):
                m=g['metrics']
                return (sum(k in m for k in ('operating_income','continuing_operations_profit','reported_segment_profit')),
                        sum(v['reconciliation_state']=='COMPONENTS_RECONCILED_TO_CFS' for v in m.values()), len(m))
            for role, gs_role in by.items():
                if gs_role:
                    best=max(map(strength,gs_role))
                    by[role]=[g for g in gs_role if strength(g)==best]
        if any(len(g)!=1 for g in by.values()):
            continue
        p,c=(by[role][0] for role in ('prior','current'))
        if any(int(c['period'][i][:4])-int(p['period'][i][:4])!=1 for i in (1,2)):
            continue
        if kind=='SEGMENT':
            measures={}
            for metric, now in c['metrics'].items():
                prev=p['metrics'].get(metric)
                if prev is None:
                    continue
                old={r['member']:r for r in prev['rows']}; new={r['member']:r for r in now['rows']}
                if set(old)!=set(new) or any((old[k]['label'],old[k]['role'],old[k]['original_member'],old[k]['concept'])!=(new[k]['label'],new[k]['role'],new[k]['original_member'],new[k]['concept']) for k in old):
                    continue
                rows=[]
                for k,r in new.items():
                    q=old[k]
                    rows.append([r['label'],r['role'],k,q['value'],r['value'],q['line'],r['line'],q['column'],r['column'],r['original_member'] if r['original_member']!=k else None])
                measures[metric]=dict(columns=['label','role','member','prior','current','prior_line','current_line','prior_column','current_column','original_member_if_different'],
                    rows=rows,concept=now['rows'][0]['concept'],prior_duration_tag=prev['rows'][0]['duration_tag'],
                    current_duration_tag=now['rows'][0]['duration_tag'],total_proofs=[prev['proof'],now['proof']],
                    reconciliation_states=[prev['reconciliation_state'],now['reconciliation_state']])
            if not measures:
                continue
            table=dict(kind='SEGMENT_COMPARISON', measures=measures)
        else:
            keys=[k for k in _CASH_METRICS.values() if k in p['metrics'] and k in c['metrics']]
            keys=list(dict.fromkeys(keys))
            if len(keys)<2:
                continue
            rows=[]
            for k in keys:
                q,r=(g['metrics'][k] for g in (p,c))
                if q['concept']!=r['concept'] or q['member']!=r['member']:
                    continue
                rows.append([k,q['value'],r['value'],q['line'],r['line'],q['column'],r['column'],r['concept'],r['member']])
            if len(rows)<2:
                continue
            states=[p['reconciliation_state'],c['reconciliation_state']]
            if not _CASH_REQUIRED<={r[0] for r in rows}:
                states=['PARTIAL_REPORTED_CASH_ADJUSTMENTS']*2
            table=dict(kind='CASH_GENERATION_COMPARISON',columns=['metric','prior','current','prior_line','current_line','prior_column','current_column','concept','member'],rows=rows,
                       prior_duration_tag=next(iter(p['metrics'].values()))['duration_tag'],current_duration_tag=next(iter(c['metrics'].values()))['duration_tag'],
                       net_income_proofs=[p['net_income_proof'],c['net_income_proof']],reconciliation_states=states)
        table.update(selection_version=VERSION,currency='KRW',unit_scale=scale,statement_basis='consolidated',
            prior_period=p['period'][1:],current_period=c['period'][1:],unit_labels=[p['unit_label'],c['unit_label']],
            scope='REPORTED_COMPARATIVE_NOTE_CONTEXT_ONLY_NO_DIRECTION_OR_VALUATION_DENOMINATOR')
        # Row lines + source XML hash locate original amounts. Preserve all
        # rows in a selected group, never squeeze out a negative component.
        if len(encoded(table)) > _MAX_GROUP_BYTES:
            continue
        line=min(r['line'] for g in (p,c) for v in g['metrics'].values()
                 for r in (v['rows'] if kind=='SEGMENT' else [v]))
        output.append(dict(section=section,scope='consolidated',line=line,classification='COMPANY_REPORTED_OBSERVATION',
            excerpt='동일 공시의 부문·현금흐름 비교 자료(세부 금액·기간 및 대조 상태는 구조화된 표 참조).',
            selection_version=VERSION,comparison_table=table))
    # Quarter and cumulative both admitted when available. Prefer complete
    # segment and cash groups, not a fixed count of favorable individual rows.
    output.sort(key=lambda r:(r['comparison_table']['kind']=='SEGMENT_COMPARISON',
                              r['comparison_table']['current_period'][0]),reverse=True)
    selected=[]; size=0; model_size=0
    for row in output:
        n=len(encoded(row)); m=len(encoded(model_table(row['comparison_table'])))
        if n+size<=_MAX_TOTAL_BYTES and m+model_size<=_MAX_MODEL_BYTES:
            selected.append(row);size+=n;model_size+=m
    return selected


def collect_groups(doc, first, last, term, lineno, proofs):
    from app.services.dart_business_report import _areas, _scoped, _blocks, _grid, plain
    candidates=[]
    for chapter, sub, start, stop in _areas(doc):
        for section, scope, a, b in _scoped(doc, chapter, sub, start, stop,
                                            economic_tables=True, comparison_tables=True):
            if scope != 'consolidated' or not re.search(r'영업부문|사업부문|부문별|부문정보|현금흐름',compact(section)):
                continue
            prev=[]
            for kind,x,y in _blocks(doc,a,b):
                if kind=='text':
                    text=plain(doc[x:y])
                    if text:
                        prev=(prev+[text])[-2:]
                    continue
                rows=_grid(doc[x:y],x,lineno)
                if not rows:
                    prev=[];continue
                head=' '.join(dict.fromkeys(c.text for row in rows for c in row)) if len(rows)<=2 else ''
                if len(head)<=220 and '단위' in head and not re.search(r'\d[,.]\d{3}',head):
                    prev=(prev+[head])[-2:];continue
                candidates.extend(segment_candidates(rows,section,prev,first,last,term,proofs))
                candidates.extend(cash_candidates(rows,section,prev,first,last,term,proofs))
                prev=[]
    return paired_groups(candidates)


def model_table(table):
    """Compact, deterministic view of a complete bound group; source keeps anchors."""
    base={k:table[k] for k in ('kind','selection_version','currency','unit_scale','statement_basis','prior_period','current_period','scope')}
    if table['kind']=='SEGMENT_COMPARISON':
        base['measures']={metric:dict(columns=['label','role','prior','current'],
            rows=[[r[0],r[1],r[3],r[4]] for r in data['rows']],
            reconciliation_states=data['reconciliation_states'],
            cfs_totals_krw=[p['value'] if p else None for p in data['total_proofs']])
            for metric,data in table['measures'].items()}
    else:
        base.update(columns=['metric','prior','current'],rows=[r[:3] for r in table['rows']],
                    reconciliation_states=table['reconciliation_states'])
    return base


def display_table(table):
    """Display only admitted bound table, not a model's new arithmetic claim."""
    if table.get('selection_version')!=VERSION or table.get('kind') not in ('SEGMENT_COMPARISON','CASH_GENERATION_COMPARISON'):
        return None
    def amount(n):
        return f'{(Decimal(n)*table["unit_scale"]/100_000_000).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP):,.2f}'
    period=f"{'~'.join(table['prior_period'])} → {'~'.join(table['current_period'])}"
    lines=[('공시 부문별 비교' if table['kind']=='SEGMENT_COMPARISON' else '공시 영업창출현금 조정 비교')+f' · 연결 · {period} · 억원(반올림)']
    if table['kind']=='SEGMENT_COMPARISON':
        for metric,data in table['measures'].items():
            lines.append(_LABELS[metric]+': 전기 → 당기 (증감)')
            for name,role,_,p,c,*_rest in data['rows']:
                label=('공시 합계' if role=='TOTAL' else '연결 조정' if role=='ADJUSTMENT' else name)
                lines.append(f'{label}: {amount(p)} → {amount(c)} ({amount(c-p)})')
            states=data['reconciliation_states']
            if 'COMPONENTS_DO_NOT_RECONCILE' in states:
                totals=[r for r in data['rows'] if r[1]=='TOTAL']
                if len(totals)==1:
                    r=totals[0]
                    prior_gap=r[3]-sum(x[3] for x in data['rows'] if x[1]!='TOTAL')
                    current_gap=r[4]-sum(x[4] for x in data['rows'] if x[1]!='TOTAL')
                    lines.append(f'공시 합계−표시 부문·조정 합계 차이: {amount(prior_gap)} → {amount(current_gap)} (억원).')
                lines.append('부문·조정 금액 합계와 연결 합계 불일치: 원인은 미확정이며 완전한 이익 기여 분해로 사용하지 않습니다.')
            elif 'REPORTED_MEASURE_NOT_RECONCILED_TO_CFS' in states:
                lines.append('공시 부문 손익 지표: 연결 영업이익·순이익으로 간주하거나 기여율을 산출하지 않습니다.')
            elif 'MEMBERS_SUM_RECONCILED_TO_CFS' in states:
                lines.append('보고 부문 합계가 연결 매출과 일치(별도 합계 행 없음).')
        lines.append('부문 수치에는 내부거래가 포함될 수 있으며 연결 조정과 합계는 중복 합산하지 않습니다. 공시 부문 금액의 비교이며 미래 이익이나 가치평가 분모가 아닙니다.')
    else:
        for metric,p,c,*_ in table['rows']:
            lines.append(f'{_LABELS[metric]}: {amount(p)} → {amount(c)} ({amount(c-p)})')
        if table['reconciliation_states']!=['FULL_GENERATION_BRIDGE_RECONCILED']*2:
            lines.append('부분 조정표 또는 합계 미대조: 완전한 현금창출 브리지로 사용하지 않습니다.')
        lines.append('조정 합계와 표시된 일부 세부 계정을 중복 합산하지 않습니다. 영업창출현금은 세금·이자 등 현금 지급 이후의 영업활동현금흐름과 구분합니다.')
    return '\n'.join(lines)


def fy1_vintage_note(context):
    """Read already-qualified B2 FY1 metadata, not a new valuation source.

    An interim disclosure after the estimate is a chronology warning only.
    No inferred Q4, normalized earnings, fiscal-year conversion, or new PE.
    This renderer supplement is opt-in for new Batch 2 observations only.
    """
    try:
        if not any(r.get('observation', {}).get('selection_version') == VERSION
                   for r in context.get('economic_context', {}).get('observations', ())):
            return None
        facts = context.get('qualified_usable_valuation_facts', {})
        items = [(ref, r) for ref, r in facts.items() if r.get('metric') == 'CURRENT_FY1_FPER'
                 and r.get('ticker') == context.get('ticker') and r.get('security_id') == context.get('security_id')]
        if len(items) != 1:
            return None
        ref, item = items[0]
        meta = item['metadata']
        if meta.get('fact_ref') != ref or meta.get('overall_direction_use') is not False:
            return None
        estimate = date.fromisoformat(meta['estimate_date'])
        period = re.fullmatch(r'(\d{4})\.(0[1-9]|1[0-2])E', meta['period'])
        if period is None:
            return None
        from calendar import monthrange
        year, month = map(int, period.groups())
        fiscal_end = date(year, month, monthrange(year, month)[1])
        fiscal_start = date(year-1, month, monthrange(year-1, month)[1])
        rows = context.get('economic_price_diagnostics', {}).get('official', {}).get('PER', {}).get('filing_observations', ())
        eligible=[]
        for r in rows:
            if (r.get('role') != 'current' or r.get('subject_class') != 'ORDINARY'
                    or r.get('statement_basis') != 'CFS' or r.get('profit_scope') != 'TOTAL'
                    or r.get('currency') != 'KRW' or r.get('unit') != 'KRW/shares'
                    or r.get('metric') not in ('basic_eps','diluted_eps')
                    or r.get('period_type') not in ('QUARTER','INTERIM_CUMULATIVE')
                    or not re.fullmatch(r'[a-f0-9]{64}', r.get('xml_sha256',''))
                    or not re.fullmatch(r'valuation-occurrence:[a-f0-9]{64}', r.get('occurrence_id',''))):
                continue
            start,end,published = (date.fromisoformat(r[k]) for k in ('period_start','period_end','publication_date'))
            if fiscal_start < start <= end <= fiscal_end and estimate < published and end <= published:
                eligible.append(r)
        if not eligible:
            return None
        latest = max(r['publication_date'] for r in eligible)
        selected = [r for r in eligible if r['publication_date']==latest]
        if len({r['accession'] for r in selected}) != 1:
            return None
        hashes=[meta['input_receipt_sha256'], *(r['xml_sha256'] for r in selected)]
        if not all(re.fullmatch(r'[a-f0-9]{64}', h) for h in hashes):
            return None
        return dict(text=(f"FY1 추정 시점 참고: KIS {meta['estimate_date']} 작성({meta['period']}) → "
                f"이후 공시 {latest}. 이 추정에 이후 공시 내용이 반영됐는지는 확인되지 않았습니다. "
                "공시 분기·누적 EPS와 연간 추정치는 기간·주식수 기준을 확인하지 않고 직접 성장률, "
                "4분기 예상 EPS 또는 새로운 가치평가 분모로 변환하지 않습니다."),
            fact_refs=[ref, *(r['occurrence_id'] for r in selected)], hashes=list(dict.fromkeys(hashes)))
    except (TypeError, KeyError, ValueError, OverflowError, AttributeError):
        return None
