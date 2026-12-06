"""Deterministic, exact-ref-bound presentation of new DART relationships.

No model-output rewriting; old accepted contexts have no new marker and no rows.
"""
from decimal import Decimal, ROUND_HALF_UP

from app.services.dart_operating_quality import VERSION, CASH_LABELS, margin_bridge, cash_bridge, table_relationships
from app.services.unified_snapshot_contract import digest


def _amount(n):
    # Preserve sign, and label rounding explicitly in each row.
    return f'{(Decimal(n)/100_000_000).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP):,.2f}억원'


def _span(period):
    return period['start']+'~'+period['end']


def presentation_rows(economic):
    observations=economic.get('observations', [])
    if not any(r.get('observation',{}).get('selection_version')==VERSION for r in observations):
        return []
    # Recompute from the visible, already source-permission-filtered operands.
    # Do not display a relationship whose operand has since been excluded.
    relationships=[r for r in (margin_bridge(observations),cash_bridge(observations),*table_relationships(observations)) if r]
    admitted={digest(r) for r in economic.get('relationships',[]) if r.get('selection_version')==VERSION}
    output=[]
    for relation in relationships:
        if digest(relation) not in admitted:
            continue
        kind=relation['kind']; refs=relation['source_refs']
        if kind=='DART_OPERATING_MARGIN_BRIDGE_CONTEXT_ONLY':
            p,c=(relation[k] for k in ('prior','current'))
            lines=[f"공시 비교 · 연결 이익 구조 ({p['period_start']}~{p['period_end']} → {c['period_start']}~{c['period_end']}; 금액 반올림)"]
            for key,label,ratio in (('gross_profit','매출총이익','gross_margin_pct'),
                    ('selling_general_admin_expense','판매비와관리비','sga_ratio_pct'),
                    ('operating_income','영업이익','operating_margin_pct')):
                lines.append(f"{label}: {_amount(p[key])} → {_amount(c[key])} · 매출 대비 {p[ratio]:.2f}% → {c[ratio]:.2f}%")
            if p['other_operating_net_residual'] or c['other_operating_net_residual']:
                lines.append('기타 영업손익 산술 잔차(계정 미확정): '+_amount(p['other_operating_net_residual'])+' → '+_amount(c['other_operating_net_residual']))
            lines.append('이익률의 회계적 구성 비교이며 가격·물량·원가의 세부 원인은 별도 근거가 필요합니다.')
        elif kind=='DART_CASH_RESOURCE_BRIDGE_CONTEXT_ONLY':
            lines=[f"공시 비교 · 연결 현금흐름 ({_span(relation['prior_period'])} → {_span(relation['current_period'])}; 금액 반올림)"]
            for metric,data in relation['accounts'].items():
                lines.append(f"{CASH_LABELS[metric]}: {_amount(data['prior'])} → {_amount(data['current'])}")
            capex=' + '.join(CASH_LABELS[m] for m in relation['selected_cash_acquisitions'])
            residual=relation['after_selected_acquisitions']
            lines.append(f"영업활동현금흐름 − ({capex}): {_amount(residual['prior'])} → {_amount(residual['current'])}")
            lines.append('명시한 취득액만 차감한 잔액입니다. 전체 투자·재무활동을 포함한 현금 증감과 구분하며, 누락된 취득항목을 0으로 가정하지 않습니다.')
            if any('adjustment' in m for m in relation['accounts']):
                lines.append('자산·부채 변동 조정은 현금흐름표의 부호 그대로이며, 표시한 일부 계정의 합은 조정 합계가 아닙니다.')
        else:
            lines=[f"공시된 주요 고객 집중도 ({relation['period_start']}~{relation['period_end']}, 연결): "
                f"{_amount(relation['customer_revenue'])} / {_amount(relation['consolidated_revenue'])} = {relation['share_pct']:.2f}% (금액 반올림). 익명 고객의 실제 신원이나 미래 매출을 의미하지 않습니다."]
        output.append(dict(key=kind.lower()+'-'+digest(relation)[:12],text='\n'.join(lines),source_refs=refs,sha256=digest(relation)))
    return output
