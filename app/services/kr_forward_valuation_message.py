"""Typed KR valuation rows; immutable detailed base, no post-render patching."""
from decimal import Decimal
from typing import Literal

from app.services.detailed_stock_message_service import (
    DetailedStockMessagePlan, DetailedUnknownMessagePlan, DetailedRow,
    detailed_render, _row, _render_rows,
)
from app.services.kr_forward_valuation_context import KrForwardValuationView, forward_states, forward_bindings
from app.services.numeric_semantic_registry import build_numeric_registry
from app.services.unified_snapshot_contract import ContractModel, digest


FPER_BASIS_FORMAT = 'kr-kis-close-fy1-eps-basis-v2'


class KrForwardMessagePlan(ContractModel):
    contract: Literal['accepted-kr-forward-valuation-message-v1'] = 'accepted-kr-forward-valuation-message-v1'
    base: DetailedStockMessagePlan | DetailedUnknownMessagePlan
    forward: KrForwardValuationView
    rows: tuple[DetailedRow, ...]
    acceptance_sha256: str


def _current_fper_row(view, bindings, view_hash):
    current = view.kis['current_fper']
    price = Decimal(current['unadjusted_close'])
    # The price receipt is independent of the chart's adjusted close. Register
    # its own price field for this display without adding a calibration fact.
    price_ref = current['price_receipt_sha256']
    price_fact = dict(fact_id=price_ref, fact_type='price', ticker=view.native.ticker,
        as_of_date=current['session_date'], fields=dict(current_price=float(price), currency='KRW'))
    price_key, = build_numeric_registry([price_fact])
    if not price_key['registered'] or price_key['unit'] != 'KRW':
        raise ValueError('kr_fper_close_numeric_registry_gap')
    ratio_key = bindings['CURRENT_FY1_FPER']['registry']
    eps_key = bindings['FY1_EPS']['registry']
    keys = (ratio_key, price_key, eps_key)
    text = (f"fPER(FY1) {Decimal(current['value']):,.2f}배 · KIS 비조정 정규장 종가 "
            f"{price:,f}원({current['session_date']}) ÷ KIS 리서치 FY1 EPS "
            f"{Decimal(current['fy1_eps']):,f}원({current['fy1_period']}, {current['eps_estimate_date']} 추정)")
    return _row('valuation', 'CURRENT_FY1_FPER', text,
        facts=tuple(key['fact_id'] for key in keys),
        hashes=(view_hash, current['receipt_sha256'], price_ref, current['eps_receipt_sha256']),
        numeric=tuple(key['fact_id'] + ':' + key['field_path'] for key in keys),
        formatting=FPER_BASIS_FORMAT)


def valuation_rows(view, *, include_price_basis=True):
    view=KrForwardValuationView.model_validate(view)
    bindings=forward_bindings(view)
    view_hash=digest(view.model_dump(mode='json'))
    rows=[]
    for item in forward_states(view):
        metric=item['metric']
        binding=bindings.get(metric)
        if include_price_basis and metric == 'CURRENT_FY1_FPER' and binding:
            rows.append(_current_fper_row(view, bindings, view_hash))
            continue
        if binding:
            value=Decimal(item['value'])
            text=f'{value:,.2f}배' if metric!='FY1_EPS' else f'{value:,f}원'
        else:
            text='N/M' if item['state']=='NOT_MEANINGFUL' else '자료 없음'
        label=item['label']+': '+text
        if item['estimate_date']:
            label+=' · KIS Research '+item['estimate_date']+' 추정'
        if item['price_date']:
            label+=' · '+item['price_date']+' 정규장 종가 기준'
        rows.append(_row('valuation',metric,label,
            facts=(item['fact_ref'],) if binding else (),
            hashes=(view_hash,item['input_receipt_sha256']),
            numeric=(binding['registry']['fact_id']+':'+binding['registry']['field_path'],) if binding else (),
            formatting='kr-fy1-distinct-current-research-valuation-v1'))
    return rows


def build_plan(packet, base, forward, *, include_price_basis=True):
    forward=KrForwardValuationView.model_validate(forward)
    detailed_render(packet,base)
    if (packet.ticker!=forward.native.ticker or base.valuation!=forward.native
            or base.source_generation_id!=forward.native.run_id):
        raise ValueError('kr_forward_render_source_binding_gap')
    # Keep the existing PER/PBR rows byte-identical. Replace only generic fPER.
    rows=tuple(r for r in base.rows if not (r.section=='valuation' and r.row_id=='valuation:fPER'))
    if len(rows)!=len(base.rows)-1:
        raise ValueError('kr_forward_generic_fper_row_not_unique')
    rows=(*rows,*valuation_rows(forward, include_price_basis=include_price_basis))
    receipt=digest(dict(base=base.model_dump(mode='json'),forward=forward.model_dump(mode='json'),
        rows=[r.model_dump(mode='json') for r in rows]))
    return KrForwardMessagePlan(base=base,forward=forward,rows=rows,acceptance_sha256=receipt)


def render(packet, plan):
    # Retained preopen plans revalidate the exact formatting in their saved rows.
    include_basis = any(row.formatting_contract == FPER_BASIS_FORMAT for row in plan.rows)
    expected=build_plan(packet,plan.base,plan.forward,include_price_basis=include_basis)
    if expected!=plan:
        raise ValueError('kr_forward_render_plan_drift')
    return detailed_render(packet,plan.base).model_copy(update={'text':_render_rows(packet,plan.rows)})


def audit(text, packet, plan):
    if render(packet,plan).text!=text:
        raise ValueError('kr_forward_post_render_mutation')
    return dict(status='PASS',acceptance_sha256=plan.acceptance_sha256,
        exact_sender_text_sha256=digest(text),post_hoc_sections=0)
