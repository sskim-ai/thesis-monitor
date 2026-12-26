"""Presentation-only sensitivity of an already matched valuation quote.

The illustrative 90%/110% cases do not estimate earnings, BPS, a fair multiple,
a preferred price or an ENTRY. No result can enter the valuation candidate catalog.
"""
from collections import Counter
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
import math
from app.services.economic_review_context import denominator_comparison_allowed

VERSION = 'CURRENT_PRICE_IMPLICATIONS_V1'
_FACTORS = (Decimal('0.9'), Decimal('1'), Decimal('1.1'))
_LABELS = {
    'FY1_EPS': 'FY1 예상 EPS', 'REPORTED_EPS': '보고 EPS', 'BPS': 'BPS',
}
_ORIGINS = {
    'REPORTED_ESTIMATE': '공개 추정',
    'PROVIDER_REPORTED_VALUE': '공급자 제공',
    'REPORTED_VALUE': '공시 보고',
    'DERIVED_VERIFIED_VALUE': '공시 검증 산출',
}


def _positive(value):
    if isinstance(value, bool):
        return None
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _finite(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (OverflowError, ValueError):
        return None


def price_implications(subject, denominators, eligible_refs, quotes):
    """Use only the valuation owner's prequalified quote/denominator pairs.

    The caller passes the recomputed quote diagnostics and registry's eligible
    denominator references, not chart prices or native provider ratios. This is
    an arithmetic output after the integrated method selection.
    """
    refs = set(eligible_refs)
    quote_by_ref = {}
    duplicates = set()
    for q in quotes:
        ref = q.get('denominator_ref')
        if ref in quote_by_ref:
            duplicates.add(ref)
        quote_by_ref[ref] = q
    results = []
    denominator_counts = Counter(d.get('ref_id') for d in denominators)
    for d in denominators:
        ref = d.get('ref_id')
        if denominator_counts[ref] != 1 or ref in duplicates or ref not in refs or d.get('subject') != subject:
            continue
        kind, origin = d.get('kind'), d.get('origin')
        if (kind not in _LABELS or origin not in _ORIGINS
                or (kind == 'FY1_EPS') != (origin == 'REPORTED_ESTIMATE')
                or not isinstance(d.get('period'), str) or not d['period']
                or not denominator_comparison_allowed(d)):
            continue
        q = quote_by_ref.get(ref) or {}
        if (q.get('kind') != kind or q.get('quote_state') != 'QUALIFIED_COMPLETED_CLOSE'
                or q.get('combined_price_authority') is not False):
            continue
        denom, price = _positive(d.get('value')), _positive(q.get('quote_value'))
        if denom is None or price is None:
            continue
        try:
            with localcontext() as ctx:
                ctx.prec = 50
                # Lower/higher illustrative denominator implies the inverse multiple.
                multiples = tuple(_finite(price/(denom * factor)) for factor in _FACTORS)
        except DecimalException:
            continue
        if any(x is None for x in multiples):
            continue
        results.append(dict(denominator_ref=ref,kind=kind,origin=origin,
            period=d['period'],multiple_unit='x',
            lower_input_multiple=multiples[0],reference_multiple=multiples[1],
            higher_input_multiple=multiples[2],factors=[0.9,1.0,1.1],
            evidence_refs=list(d.get('evidence_refs') or ()),
            scope='FIXED_QUALIFIED_VALUATION_QUOTE_ARITHMETIC_ONLY',
            price_target_authority=False,action_authority=False))
    return results


def _qualifies(row):
    return (isinstance(row.get('denominator_ref'), str) and bool(row['denominator_ref'])
            and isinstance(row.get('period'), str) and bool(row['period'])
            and isinstance(row.get('evidence_refs'), list)
            and row.get('scope') == 'FIXED_QUALIFIED_VALUATION_QUOTE_ARITHMETIC_ONLY'
            and row.get('price_target_authority') is False and row.get('action_authority') is False
            and row.get('factors') == [0.9,1.0,1.1]
            and row.get('kind') in _LABELS and row.get('origin') in _ORIGINS
            and all(type(row.get(k)) in (int, float) and _positive(row.get(k)) for k in ('lower_input_multiple','reference_multiple','higher_input_multiple'))
            and row['lower_input_multiple'] >= row['reference_multiple'] >= row['higher_input_multiple'])


def implication_lines(value):
    review = value.get('economic_review_context') or {}
    block = review.get('price_implications') or {}
    if (value.get('candidate') is not None or block.get('version') != VERSION
            or block.get('price_target_authority') is not False):
        return []
    lines = []
    for row in block.get('rows', ()):
        if not _qualifies(row):
            continue
        metric = 'PBR' if row['kind'] == 'BPS' else 'PER'
        lines.append(f"현재 가치평가 가격 역산 민감도 · {_LABELS[row['kind']]} ({_ORIGINS[row['origin']]} · {row['period']}) "
            f"{metric} {row['reference_multiple']:.2f}배. 주당 기준값을 가상 -10% / +10%로 바꾸고 같은 가격을 유지하려면 "
            f"각각 {row['lower_input_multiple']:.2f}배 / {row['higher_input_multiple']:.2f}배가 필요합니다. "
            "산술 예시이며 이익 전망·적정 배수·목표가·매매 조건이 아닙니다.")
    return lines


def implication_registry(value):
    review = value.get('economic_review_context') or {}
    block = review.get('price_implications') or {}
    if (value.get('candidate') is not None or block.get('version') != VERSION
            or block.get('price_target_authority') is not False):
        return []
    result = []
    for row in block.get('rows', ()):
        if not _qualifies(row):
            continue
        for change in (-10, 10):
            result.append(dict(key='fixed-quote-illustration:'+row['denominator_ref']+':'+str(change),
                value=change,unit='%',value_kind='DERIVED',registered=True,
                input_kind='ILLUSTRATIVE_ARITHMETIC_FACTOR',
                formula='100 * (illustrative factor - 1)',
                denominator_ref=row['denominator_ref'],owner_receipt_sha256=value['owner_receipt_sha256'],
                evidence_refs=[]))
        for key in ('lower_input_multiple','reference_multiple','higher_input_multiple'):
            result.append(dict(key='fixed-quote-implication:'+row['denominator_ref']+':'+key,
                value=row[key],unit='x',value_kind='DERIVED',registered=True,
                input_kind='FACT_AND_ILLUSTRATIVE_ARITHMETIC_FACTOR',
                formula='qualified economic close / (owned per-share input * illustrative factor)',
                denominator_ref=row['denominator_ref'],owner_receipt_sha256=value['owner_receipt_sha256'],
                evidence_refs=row['evidence_refs']))
    return result
